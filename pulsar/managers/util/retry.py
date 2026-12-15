import logging
from time import sleep
from typing import (
    Optional,
    TYPE_CHECKING,
)

from typing_extensions import Protocol

if TYPE_CHECKING:
    from pulsar.managers.staging.gate import StagingGate

log = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = -1  # By default don't retry.
DEFAULT_INTERVAL_START = 2.0
DEFAULT_INTERVAL_MAX = 30.0
DEFAULT_INTERVAL_STEP = 2.0
DEFAULT_CATCH = (Exception,)


def _always_retry(_exc):
    return True


DEFAULT_SHOULD_RETRY = _always_retry

DEFAULT_DESCRIPTION = "action"


class Hold(Protocol):
    """Asked by the retry loop around each attempt, such as a ``StagingGate.hold``."""

    def wait(self, description: Optional[str] = None) -> bool:
        """Wait until the next attempt may go ahead; false to skip it and return ``None``."""

    def sleep(self, seconds: float) -> None:
        """Sleep between retries."""

    def failed(self, exc: BaseException) -> bool:
        """Note a retryable failure; true to wait again without spending a retry."""

    def refused(self) -> None:
        """Note that the attempt failed with a permanent error, which is an answer."""

    def succeeded(self) -> None:
        """Note that the attempt returned."""


class NoHold:
    """Lets every attempt go ahead."""

    def wait(self, description: Optional[str] = None) -> bool:
        return True

    def sleep(self, seconds: float) -> None:
        sleep(seconds)

    def failed(self, exc: BaseException) -> bool:
        return False

    def refused(self) -> None:
        pass

    def succeeded(self) -> None:
        pass


NO_HOLD = NoHold()


class RetryActionExecutor:

    def __init__(self, **kwds):
        # Use variables that match kombu to keep things consistent across
        # Pulsar.
        # http://ask.github.io/kombu/reference/kombu.connection.html#kombu.connection.BrokerConnection.ensure_connection
        raw_max_retries = kwds.get("max_retries", DEFAULT_MAX_RETRIES)
        self.max_retries = None if not raw_max_retries else int(raw_max_retries)
        self.interval_start = float(kwds.get("interval_start", DEFAULT_INTERVAL_START))
        self.interval_step = float(kwds.get("interval_step", DEFAULT_INTERVAL_STEP))
        self.interval_max = float(kwds.get("interval_max", DEFAULT_INTERVAL_MAX))
        self.errback = kwds.get("errback", self.__default_errback)
        self.catch = kwds.get("catch", DEFAULT_CATCH)
        self.should_retry = kwds.get("should_retry", DEFAULT_SHOULD_RETRY)
        # A StagingGate, which holds staging while it is paused or its host is down.
        self.gate: Optional[StagingGate] = kwds.get("gate")

        self.default_description = kwds.get("description", DEFAULT_DESCRIPTION)

    def hold(self, staging_action, was_cancelled=None) -> Hold:
        """What holds the attempts at transferring ``staging_action``, to pass to :meth:`execute`."""
        if self.gate is None:
            return NO_HOLD
        return self.gate.hold(staging_action, was_cancelled)

    def execute(self, action, description=None, hold: Optional[Hold] = None):
        """Run ``action``, retrying it if it fails, and asking ``hold`` around each attempt.

        Without a ``hold``, the executor's gate still holds the attempts while staging
        is paused and interrupts them on shutdown.
        """
        if hold is None:
            hold = self.hold(None)
        def on_error(exc, intervals, retries, interval=0):
            interval = next(intervals)
            if self.errback:
                errback_args = [exc, interval]
                if description is not None:
                    errback_args.append(description)
                self.errback(exc, interval, description)
            return interval

        return _retry_over_time(
            action,
            catch=self.catch,
            max_retries=self.max_retries,
            interval_start=self.interval_start,
            interval_step=self.interval_step,
            interval_max=self.interval_max,
            errback=on_error,
            should_retry=self.should_retry,
            hold=hold,
            description=description,
        )

    def __default_errback(self, exc, interval, description=None):
        description = description or self.default_description
        log.info(
            "Failed to execute %s, retrying in %s seconds.",
            description,
            interval,
            exc_info=exc,
        )


# Following functions are derived from Kombu versions @
# https://github.com/celery/kombu/blob/master/kombu/utils/__init__.py
# BSD License (https://github.com/celery/kombu/blob/master/LICENSE)
def _retry_over_time(
    fun,
    catch,
    args=[],
    kwargs={},
    errback=None,
    max_retries=None,
    interval_start=2,
    interval_step=2,
    interval_max=30,
    should_retry=DEFAULT_SHOULD_RETRY,
    hold: Hold = NO_HOLD,
    description=None,
):
    """Retry the function over and over until max retries is exceeded.

    For each retry we sleep a for a while before we try again, this interval
    is increased for every retry until the max seconds is reached.

    :param fun: The function to try
    :param catch: Exceptions to catch, can be either tuple or a single
        exception class.
    :keyword args: Positional arguments passed on to the function.
    :keyword kwargs: Keyword arguments passed on to the function.
    :keyword max_retries: Maximum number of retries before we give up.
        If this is not set, we will retry forever.
    :keyword interval_start: How long (in seconds) we start sleeping between
        retries.
    :keyword interval_step: By how much the interval is increased for each
        retry.
    :keyword interval_max: Maximum number of seconds to sleep between retries.
    :keyword should_retry: Predicate ``(exc) -> bool`` evaluated on each
        caught exception. If it returns False the exception is re-raised
        immediately without sleeping. Defaults to retrying on every caught
        exception.
    :keyword hold: A :class:`NoHold` or ``StagingGate.hold``, asked around each
        attempt. Failures while it holds attempts do not count against ``max_retries``.

    """
    retries = 0
    interval_range = __fxrange(
        interval_start, interval_max + interval_start, interval_step, repeatlast=True
    )
    while True:
        if not hold.wait(description):
            # The job was cancelled: nothing to transfer.
            return None
        try:
            result = fun(*args, **kwargs)
        except catch as exc:
            if not should_retry(exc):
                hold.refused()
                raise
            if hold.failed(exc):
                # Staging is paused or the target is down: wait in the hold, however
                # long that takes, instead of spending a retry.
                continue
            if max_retries and retries >= max_retries:
                raise
            tts = float(
                errback(exc, interval_range, retries)
                if errback
                else next(interval_range)
            )
            retries += 1
            if tts:
                hold.sleep(tts)
        else:
            hold.succeeded()
            return result


def __fxrange(start=1.0, stop=None, step=1.0, repeatlast=False):
    cur = start * 1.0
    while 1:
        if not stop or cur <= stop:
            yield cur
            cur += step
        else:
            if not repeatlast:
                break
            yield cur - step
