from unittest import TestCase

from pulsar.user_auth.manager import UserAuthManager
from .test_utils import (
    get_failing_user_auth_manager,
    get_test_user_auth_manager,
)


class UserAuthorizationTestCase(TestCase):

    def setUp(self):
        self.authorizer = get_test_user_auth_manager()
        self.failing_authorizer = get_failing_user_auth_manager()

    def test_passes(self):
        self.authorizer.authorize("123", None)

    def test_fails(self):
        with self.unauthorized_expectation():
            self.failing_authorizer.authorize("123", None)

    def test_userlist_without_authentication_fails(self):
        authorizer = UserAuthManager({
            "user_auth": {
                "authorization": [{"type": "userlist", "userlist_allowed_users": ["xxx"]}],
            }
        })
        with self.assertRaisesRegex(Exception, "configure an authentication plugin"):
            authorizer.authorize("123", None)

    def unauthorized_expectation(self):
        return self.assertRaises(Exception)
