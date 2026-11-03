import os
import stat
import time
from collections import deque
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

import pytest
import requests
from galaxy.tool_util.deps.dependencies import DependenciesDescription
from galaxy.tool_util.deps.requirements import ToolRequirement

from pulsar.client import (
    client as client_module,
    util as client_util,
)
from pulsar.client.action_mapper import FileActionMapper
from pulsar.client.client import JobClient
from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.job_directory import RemoteJobDirectory
from pulsar.client.manager import build_client_manager
from pulsar.client.staging.down import (
    finish_job,
    ResultsCollector,
)
from pulsar.client.staging.inputs import (
    CLIENT_INPUT_PATH_TYPES,
    ClientInput,
    ClientInputs,
)
from pulsar.client.staging.models import (
    ClientJobDescription,
    ClientOutputs,
    PulsarOutputs,
)
from pulsar.client.staging.up import (
    submit_job,
    TransferTracker,
)
from pulsar.client.test.check import MockTool
from pulsar.client.test.test_common import write_config
from pulsar.client.util import PathHelper
from pulsar.managers.base import JobDirectory
from pulsar.managers.staging.pre import preprocess
from pulsar.managers.util.retry import RetryActionExecutor
from .test_utils import (
    files_server,
    server_for_test_app,
    TempDirectoryTestCase,
    test_pulsar_app,
    wait_for,
)

TEST_REQUIREMENT_1 = ToolRequirement("test1", "1.0")
TEST_REQUIREMENT_2 = ToolRequirement("test2", "1.0")
TEST_ENV_1 = {"name": "x", "value": "y"}
TEST_TOKEN_ENDPOINT = "endpoint"


class TestStager(TempDirectoryTestCase):

    def setUp(self):
        super().setUp()
        from .test_utils import get_test_tool
        self.tool = get_test_tool()
        self.client = MockClient(self.temp_directory, self.tool)
        inputs = self.__setup_inputs()
        self.client_job_description = ClientJobDescription(
            tool=self.tool,
            command_line="run_test.exe",
            config_files=[],
            input_files=inputs,
            client_outputs=ClientOutputs("/galaxy/database/working_directory/1", []),
            working_directory="/galaxy/database/working_directory/1",
            dependencies_description=DependenciesDescription(requirements=[TEST_REQUIREMENT_1, TEST_REQUIREMENT_2]),
            env=[TEST_ENV_1],
            rewrite_paths=False,
        )
        self.job_config = {
            "configs_directory": "/pulsar/staging/1/configs",
            "working_directory": "/pulsar/staging/1/working",
            "outputs_directory": "/pulsar/staging/1/outputs",
            "system_properties": {
                "separator": "\\",
            },
        }

    def __setup_inputs(self):
        files_directory = os.path.join(self.temp_directory, "files")
        os.makedirs(files_directory)
        self.input1 = os.path.join(files_directory, "dataset_1.dat")
        self.input1_files_path = os.path.join(files_directory, "dataset_1_files")
        os.makedirs(self.input1_files_path)
        open(self.input1, "wb").write(b"012345")
        self.input2 = os.path.join(files_directory, "dataset_2.dat")
        open(self.input2, "wb").write(b"6789")
        return [self.input1, self.input2]

    def test_launch_carries_the_output_targets_url_galaxy_issued(self):
        self.client_job_description.output_targets_url = "https://galaxy.example/api/jobs/1/staging/output_targets?sig=x"
        self._submit()
        assert self.client.launched_remote_staging["output_targets_url"] == (
            "https://galaxy.example/api/jobs/1/staging/output_targets?sig=x"
        )

    def test_launch_carries_no_output_targets_url_by_default(self):
        self._submit()
        assert "output_targets_url" not in self.client.launched_remote_staging

    def test_tool_file_rewrite(self):
        self.client_job_description.rewrite_paths = True
        tool_dir = os.path.abspath(self.tool.tool_dir)
        command_line = "python %s/tool1_wrapper.py" % tool_dir
        self.client_job_description.command_line = command_line
        rewritten_command_line = "python /pulsar/staging/1/tools/tool1_wrapper.py"
        self.client.expect_put_paths(["/pulsar/staging/1/tools/tool1_wrapper.py"])
        self.client.expect_command_line(rewritten_command_line)
        self._submit()
        uploaded_file1 = self.client.put_files[0]
        assert uploaded_file1[1] == "tool"
        self.assertEqual(uploaded_file1[0], "%s/tool1_wrapper.py" % tool_dir)

    def test_tool_file_reference_is_normalized(self):
        self.client_job_description.rewrite_paths = True
        tool_dir = os.path.abspath(self.tool.tool_dir)
        self.client_job_description.command_line = f"python {tool_dir}/../{os.path.basename(tool_dir)}/tool1_wrapper.py"
        self.client.expect_put_paths(["/pulsar/staging/1/tools/tool1_wrapper.py"])
        self.client.expect_command_line("python /pulsar/staging/1/tools/tool1_wrapper.py")
        self._submit()
        assert self.client.put_files[0][:3] == ("%s/tool1_wrapper.py" % tool_dir, "tool", "tool1_wrapper.py")

    def test_tool_file_reference_outside_tool_directory_is_not_staged(self):
        self.client_job_description.rewrite_paths = True
        tool_dir = os.path.abspath(self.tool.tool_dir)
        secret = os.path.join(self.temp_directory, "secret")
        open(secret, "w").write("secret")
        command_line = f"python {tool_dir}/{os.path.relpath(secret, tool_dir)}"
        self.client_job_description.command_line = command_line
        self.client.expect_command_line(command_line)
        self._submit()
        assert self.client.put_files == []

    def test_unstructured_path_is_normalized_and_stays_inside_mapped_path(self):
        self.client_job_description.rewrite_paths = True
        ref = os.path.join(self.temp_directory, "ref")
        outside = os.path.join(self.temp_directory, "outside")
        os.makedirs(os.path.join(outside, "inner"))
        os.makedirs(ref)
        os.symlink(os.path.join(outside, "inner"), os.path.join(ref, "link"))
        for path in [os.path.join(ref, "genome.fa"), os.path.join(outside, "genome.fa"), os.path.join(self.temp_directory, "secret")]:
            open(path, "w").write(path)
        self.client.set_action_map_config({"paths": [{"path": ref, "path_types": "*any*"}]})
        escaping_path = f"{ref}/../secret"
        self.client_job_description.command_line = f"foo.exe {ref}/link/../genome.fa {escaping_path}"
        self.client.expect_put_paths(["/pulsar/staging/1/other/genome.fa"])
        self.client.expect_command_line(f"foo.exe /pulsar/staging/1/other/genome.fa {escaping_path}")
        self._submit()
        assert [put_file[:2] for put_file in self.client.put_files] == [(os.path.join(ref, "genome.fa"), "unstructured")]

    def test_resolving_a_reference_leaves_longer_paths_alone(self):
        self.client_job_description.rewrite_paths = True
        ref = os.path.join(self.temp_directory, "ref")
        os.makedirs(os.path.join(ref, "g"))
        open(os.path.join(ref, "g", "hg19.fa"), "w").write("x")
        self.client.set_action_map_config({"paths": [{"path": ref, "path_types": "*any*"}]})
        self.client_job_description.command_line = f"foo.exe --dir {ref}/g/ --fa {ref}/g/hg19.fa --x {ref}/sub/../g/hg19.fa"
        self.client.put_file = lambda path, type, name, contents, action_type="transfer", executable=False: {
            "path": path.replace(ref, "/remote/ref")
        }
        self.client.expect_command_line("foo.exe --dir /remote/ref/g/ --fa /remote/ref/g/hg19.fa --x /remote/ref/g/hg19.fa")
        self._submit()

    def test_input_extra_rewrite(self):
        self.client_job_description.rewrite_paths = True
        extra_file = os.path.join(self.input1_files_path, "moo", "cow.txt")
        os.makedirs(os.path.dirname(extra_file))
        open(extra_file, "w").write("Hello World!")
        command_line = "test.exe %s" % extra_file
        self.client_job_description.command_line = command_line
        self.client.expect_command_line("test.exe /pulsar/staging/1/inputs/dataset_1_files/moo/cow.txt")
        self.client.expect_put_paths(["/pulsar/staging/1/inputs/dataset_1_files/moo/cow.txt"])
        self._submit()
        uploaded_file1 = self.client.put_files[0]
        assert uploaded_file1[1] == "input"
        assert uploaded_file1[0] == extra_file

    def test_unstructured_rewrite(self):
        self.client_job_description.rewrite_paths = True
        self.client.set_action_map_config({"paths": [
            {"path": self.temp_directory, "path_types": "*any*"}
        ]})
        local_unstructured_file = os.path.join(self.temp_directory, "A_RANDOM_FILE")
        open(local_unstructured_file, "wb").write(b"Hello World!")
        command_line = "foo.exe %s" % local_unstructured_file
        self.client_job_description.command_line = command_line
        self.client.expect_put_paths(["/pulsar/staging/1/other/A_RANDOM_FILE"])
        self.client.expect_command_line("foo.exe /pulsar/staging/1/other/A_RANDOM_FILE")
        self._submit()
        uploaded_file1 = self.client.put_files[0]
        assert uploaded_file1[1] == "unstructured"
        self.assertEqual(uploaded_file1[0], local_unstructured_file)

    def test_file_actions_by_dict(self):
        self.client_job_description.rewrite_paths = True
        self.client.set_action_map_config({"paths": [
            {"path": self.temp_directory, "path_types": "*any*"},
        ]}, by_path=False)
        local_unstructured_file = os.path.join(self.temp_directory, "A_RANDOM_FILE")
        open(local_unstructured_file, "wb").write(b"Hello World!")
        command_line = "foo.exe %s" % local_unstructured_file
        self.client_job_description.command_line = command_line
        self.client.expect_put_paths(["/pulsar/staging/1/other/A_RANDOM_FILE"])
        self.client.expect_command_line("foo.exe /pulsar/staging/1/other/A_RANDOM_FILE")
        self._submit()
        uploaded_file1 = self.client.put_files[0]
        assert uploaded_file1[1] == "unstructured"
        self.assertEqual(uploaded_file1[0], local_unstructured_file)

    def test_submit_no_rewrite(self):
        # Expect no rewrite of paths
        command_line_template = "run_test.exe --input1=%s --input2=%s"
        command_line = command_line_template % (self.input1, self.input2)
        self.client_job_description.command_line = command_line
        self.client.expect_command_line(command_line)
        self._submit()
        self._assert_inputs_uploaded()

    def test_submit_rewrite(self):
        self.client_job_description.rewrite_paths = True
        command_line_template = "run_test.exe --input1=%s --input2=%s"
        self.client_job_description.command_line = command_line_template % (self.input1, self.input2)
        rewritten_paths = (
            '/pulsar/staging/1/inputs/dataset_1.dat',
            '/pulsar/staging/1/inputs/dataset_2.dat',
        )
        self.client.expect_command_line(command_line_template % rewritten_paths)
        self._submit()
        self._assert_inputs_uploaded()

    def test_input_with_url_is_staged_from_the_url_without_a_local_file(self):
        # Galaxy need not pull an input into its cache when it hands out a URL for it.
        self.client.default_file_action = "remote_transfer"
        self.job_config["job_directory"] = "/pulsar/staging/1"
        never_pulled = os.path.join(self.temp_directory, "files", "dataset_3.dat")
        url = "https://galaxy.test/api/jobs/1/staging/inputs/dataset/3?exp=1&sig=abc"
        self.client_job_description.client_inputs = ClientInputs(
            [ClientInput(never_pulled, CLIENT_INPUT_PATH_TYPES.INPUT_PATH, url=url)]
        )
        self._submit()
        staged_inputs = [
            (staged["name"], staged["action"]["url"])
            for staged in self.client.launched_remote_staging["setup"]
            if staged["type"] == "input"
        ]
        assert staged_inputs == [("dataset_3.dat", url)]

    def test_input_with_url_staged_by_a_local_action_must_exist(self):
        # Only remote transfers fetch from the URL: other actions read the path.
        self._assert_url_input_needs_its_path("transfer")

    def test_input_with_url_staged_by_a_remote_copy_must_exist(self):
        self._assert_url_input_needs_its_path("remote_copy")

    def _assert_url_input_needs_its_path(self, file_action):
        self.client.default_file_action = file_action
        self.job_config["job_directory"] = "/pulsar/staging/1"
        never_pulled = os.path.join(self.temp_directory, "files", "dataset_3.dat")
        url = "https://galaxy.test/api/jobs/1/staging/inputs/dataset/3?exp=1&sig=abc"
        self.client_job_description.client_inputs = ClientInputs(
            [ClientInput(never_pulled, CLIENT_INPUT_PATH_TYPES.INPUT_PATH, url=url)]
        )
        with pytest.raises(Exception, match="non-existent file"):
            self._submit()

    def test_empty_extra_files_manifest_stages_nothing_without_a_local_directory(self):
        self.client.default_file_action = "remote_transfer"
        self.job_config["job_directory"] = "/pulsar/staging/1"
        never_pulled = os.path.join(self.temp_directory, "files", "dataset_3_files")
        self.client_job_description.client_inputs = ClientInputs(
            [ClientInput(never_pulled, CLIENT_INPUT_PATH_TYPES.INPUT_EXTRA_FILES_PATH, extra_files={})]
        )
        self._submit()
        staged = self.client.launched_remote_staging.get("setup", [])
        assert [action for action in staged if action["type"] == "input"] == []

    def test_extra_files_manifest_staged_by_an_action_that_reads_its_path_must_exist(self):
        self.client.default_file_action = "transfer"
        never_pulled = os.path.join(self.temp_directory, "files", "dataset_3_files")
        manifest = {"index.html": "https://galaxy.test/staging/extra/3/index.html?sig=b"}
        self.client_job_description.client_inputs = ClientInputs(
            [ClientInput(never_pulled, CLIENT_INPUT_PATH_TYPES.INPUT_EXTRA_FILES_PATH, extra_files=manifest)]
        )
        with pytest.raises(Exception, match="non-existent file"):
            self._submit()

    def test_extra_files_manifest_is_staged_from_urls_without_a_local_directory(self):
        # Galaxy lists a composite input's extra files from the object store and
        # hands out one URL per file, so the directory need not exist locally.
        self.client.default_file_action = "remote_transfer"
        self.job_config["job_directory"] = "/pulsar/staging/1"
        self.job_config["system_properties"]["separator"] = "/"
        never_pulled = os.path.join(self.temp_directory, "files", "dataset_3_files")
        manifest = {
            "moo/cow.txt": "https://galaxy.test/staging/extra/3/moo/cow.txt?sig=a",
            "index.html": "https://galaxy.test/staging/extra/3/index.html?sig=b",
        }
        self.client_job_description.client_inputs = ClientInputs(
            [ClientInput(never_pulled, CLIENT_INPUT_PATH_TYPES.INPUT_EXTRA_FILES_PATH, extra_files=manifest)]
        )
        self._submit()
        staged_inputs = {
            staged["name"]: staged["action"]["url"]
            for staged in self.client.launched_remote_staging["setup"]
            if staged["type"] == "input"
        }
        assert staged_inputs == {
            "dataset_3_files/moo/cow.txt": manifest["moo/cow.txt"],
            "dataset_3_files/index.html": manifest["index.html"],
        }

    def test_extra_files_manifest_naming_a_file_outside_its_directory_is_refused(self):
        # "../dataset_4.dat" would otherwise be staged over the job's dataset_4.dat input.
        self.client.default_file_action = "remote_transfer"
        self.job_config["job_directory"] = "/pulsar/staging/1"
        self.job_config["system_properties"]["separator"] = "/"
        never_pulled = os.path.join(self.temp_directory, "files", "dataset_3_files")
        for name in ["../dataset_4.dat", "moo/../../dataset_4.dat", "/etc/passwd"]:
            manifest = {name: "https://galaxy.test/staging/extra/3/x?sig=c"}
            self.client_job_description.client_inputs = ClientInputs(
                [ClientInput(never_pulled, CLIENT_INPUT_PATH_TYPES.INPUT_EXTRA_FILES_PATH, extra_files=manifest)]
            )
            with pytest.raises(Exception, match="names a file outside it"):
                self._submit()

    def test_url_inputs_are_fetched_into_the_job_directory_by_pulsar(self):
        # The client describes the inputs and Pulsar's preprocessing fetches each one from
        # its URL; none of them exists at its path on Galaxy.
        store = os.path.join(self.temp_directory, "object_store")
        contents = {
            "dataset": b"dataset",
            "metadata": b"metadata",
            "extra/index.html": b"index",
            "extra/moo/cow.txt": b"cow",
        }
        for name, data in contents.items():
            os.makedirs(os.path.dirname(os.path.join(store, name)), exist_ok=True)
            open(os.path.join(store, name), "wb").write(data)
        galaxy_files = os.path.join(self.temp_directory, "files")
        job_directory = JobDirectory(os.path.join(self.temp_directory, "pulsar_staging"), "1")
        self.client.default_file_action = "remote_transfer"
        self.job_config["job_directory"] = job_directory.path
        self.job_config["system_properties"]["separator"] = "/"

        with files_server(store) as server:
            def url(name):
                return "{}?{}".format(server.application_url, urlencode({"path": os.path.join(store, name)}))

            self.client_job_description.client_inputs = ClientInputs([
                ClientInput(
                    os.path.join(galaxy_files, "dataset_3.dat"),
                    CLIENT_INPUT_PATH_TYPES.INPUT_PATH,
                    url=url("dataset"),
                ),
                ClientInput(
                    os.path.join(galaxy_files, "_metadata_files", "metadata_4.dat"),
                    CLIENT_INPUT_PATH_TYPES.INPUT_METADATA_PATH,
                    url=url("metadata"),
                ),
                ClientInput(
                    os.path.join(galaxy_files, "dataset_3_files"),
                    CLIENT_INPUT_PATH_TYPES.INPUT_EXTRA_FILES_PATH,
                    extra_files={"index.html": url("extra/index.html"), "moo/cow.txt": url("extra/moo/cow.txt")},
                ),
            ])
            self._submit()
            preprocess(
                job_directory,
                self.client.launched_remote_staging["setup"],
                RetryActionExecutor(),
                was_cancelled=lambda: False,
            )

        inputs_directory = job_directory.inputs_directory()

        def staged(*path):
            return open(os.path.join(inputs_directory, *path), "rb").read()

        assert staged("dataset_3.dat") == b"dataset"
        assert staged("metadata_metadata_4.dat") == b"metadata"
        assert staged("dataset_3_files", "index.html") == b"index"
        assert staged("dataset_3_files", "moo", "cow.txt") == b"cow"

    def test_staging_manifest_callback_lists_remote_transfer_paths_before_launch(self):
        files_directory = os.path.dirname(self.input1)
        inputs = {}
        for action_type in ["remote_transfer", "remote_transfer_tus", "remote_copy", "copy", "transfer", "none"]:
            path = os.path.join(files_directory, f"{action_type}_input.dat")
            with open(path, "w") as f:
                f.write(action_type)
            inputs[action_type] = path
        self.client_job_description.client_inputs = ClientInputs.for_simple_input_paths(list(inputs.values()))
        self.client.files_endpoint = "http://galaxy.test/api/jobs/1/files?job_key=x"
        self.client.set_action_map_config({"paths": [
            {"path": path, "action": action_type} for action_type, path in inputs.items()
        ]})
        self.client.expect_put_paths([
            "/pulsar/staging/1/inputs/copy_input.dat",
            "/pulsar/staging/1/inputs/transfer_input.dat",
        ])
        self.job_config["job_directory"] = "/pulsar/staging/1"
        events = []
        launch = self.client.launch

        def record_launch(**kwds):
            events.append("launch")
            return launch(**kwds)

        self.client.launch = record_launch
        submit_job(
            self.client,
            self.client_job_description,
            self.job_config,
            staging_manifest_callback=lambda paths: events.append(paths),
        )
        assert events == [[inputs["remote_transfer"], inputs["remote_transfer_tus"]], "launch"]

    def test_staging_manifest_callback_without_remote_transfers(self):
        manifests = []
        self._submit(staging_manifest_callback=manifests.append)
        assert manifests == [[]]

    def _assert_inputs_uploaded(self):
        # Expect both files staged
        uploaded_file1 = self.client.put_files[0]
        assert uploaded_file1[1] == "input"
        assert uploaded_file1[0] == self.input1
        uploaded_file2 = self.client.put_files[1]
        assert uploaded_file2[1] == "input"
        assert uploaded_file2[0] == self.input2

    def _submit(self, **kwds):
        return submit_job(self.client, self.client_job_description, self.job_config, **kwds)


class MockClient:

    def __init__(self, temp_directory, tool):
        self.temp_directory = temp_directory
        self.job_directory = None
        self.default_file_action = "transfer"
        self.action_config_path = None
        self.files_endpoint = None
        self.token_endpoint = TEST_TOKEN_ENDPOINT
        self.expected_tool = tool
        self.job_id = "1234"
        self.expected_command_line = None
        self.expect_put_paths([
            '/pulsar/staging/1/inputs/dataset_1.dat',
            '/pulsar/staging/1/inputs/dataset_2.dat',
        ])
        self.put_files = []
        self.put_executables = {}
        self.launched_remote_staging = None

    def set_action_map_config(self, config, by_path=True):
        if by_path:
            self.action_config_path = write_config(self, config, name="actions.yaml")
        else:
            self.file_actions = config

    def expect_put_paths(self, paths):
        self.put_paths = deque(paths)

    def setup(self, tool_id, tool_version, use_metadata=False):
        assert tool_id == self.expected_tool.id
        assert tool_version == self.expected_tool.version
        return {}

    def launch(self, command_line, dependencies_description, job_config={}, remote_staging={}, env=[], dynamic_file_sources=None,
               token_endpoint=None):
        if self.expected_command_line is not None:
            message = f"Excepected command line {self.expected_command_line}, got {command_line}"
            assert self.expected_command_line == command_line, message
        assert dependencies_description.requirements == [TEST_REQUIREMENT_1, TEST_REQUIREMENT_2]
        assert token_endpoint == TEST_TOKEN_ENDPOINT
        assert env == [TEST_ENV_1]
        self.launched_remote_staging = remote_staging

    def expect_command_line(self, expected_command_line):
        self.expected_command_line = expected_command_line

    def put_file(self, path, type, name, contents, action_type='transfer', executable=False):
        self.put_files.append((path, type, name, contents))
        self.put_executables[path] = executable
        return {"path": self.put_paths.popleft()}


def test_only_executable_tool_files_staged_executable(tmp_path):
    tool_dir = tmp_path / "tool"
    tool_dir.mkdir()
    helper = tool_dir / "helper.sh"
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    data = tool_dir / "data.txt"
    data.write_text("data\n")
    data.chmod(0o644)
    executable_input = tmp_path / "input.sh"
    executable_input.write_text("#!/bin/sh\n")
    executable_input.chmod(0o755)
    tool = MockTool(str(tool_dir))
    client = MockClient(str(tmp_path), tool)
    client.expect_put_paths(["/pulsar/staging/1/staged"] * 3)
    client_job_description = ClientJobDescription(
        tool=tool,
        command_line=f"{helper} {executable_input} < {data}",
        input_files=[str(executable_input)],
        working_directory=str(tmp_path / "working"),
        dependencies_description=DependenciesDescription(requirements=[TEST_REQUIREMENT_1, TEST_REQUIREMENT_2]),
        env=[TEST_ENV_1],
        rewrite_paths=True,
    )
    job_config = {
        "configs_directory": "/pulsar/staging/1/configs",
        "working_directory": "/pulsar/staging/1/working",
        "outputs_directory": "/pulsar/staging/1/outputs",
        "system_properties": {"separator": "/"},
    }
    submit_job(client, client_job_description, job_config)
    assert client.put_executables == {str(helper): True, str(data): False, str(executable_input): False}


@pytest.mark.parametrize("file_action, interface", [
    ("copy", "embedded"),
    ("transfer", "embedded"),
    ("transfer", "http"),
    ("remote_copy", "embedded"),
    ("hardlink", "embedded"),
    ("remote_hardlink", "embedded"),
])
def test_staged_tool_files_keep_executable_bit(tmp_path, file_action, interface):
    # Stage the tool directory the way Galaxy's Pulsar runners do with
    # rewrite_parameters: true.
    tool_dir = tmp_path / "tool"
    tool_dir.mkdir()
    helper = tool_dir / "helper.sh"
    helper.write_text("#!/bin/sh\necho ran > helper_ran\n")
    # Group and others can read but not execute, so widening would show.
    helper.chmod(0o744)
    data = tool_dir / "data.txt"
    data.write_text("data\n")
    data.chmod(0o644)
    tool = MockTool(str(tool_dir))
    client_job_description = ClientJobDescription(
        tool=tool,
        command_line=f"{helper} < {data}",
        working_directory=str(tmp_path / "working"),
        rewrite_paths=True,
    )
    with _pulsar_client(interface, {"default_file_action": file_action}) as (client, manager):
        submit_job(client, client_job_description)
        job_directory = manager.job_directory("1")

        # remote_copy stages the files in the background, before the command runs.
        wait_for(client.get_status, "the job to complete", until=lambda status: status == "complete", timeout=30)
        staged_helper = job_directory.calculate_path("helper.sh", "tool")
        staged_data = job_directory.calculate_path("data.txt", "tool")
        assert os.stat(staged_helper).st_mode & stat.S_IXUSR
        assert not os.stat(staged_data).st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        assert os.path.exists(os.path.join(job_directory.working_directory(), "helper_ran"))
        # Hardlink actions share the source inode, which must stay untouched.
        assert stat.S_IMODE(helper.stat().st_mode) == 0o744
        client.clean()


@contextmanager
def _pulsar_client(interface, destination_params):
    """Yield a client for job "1" and the Pulsar manager it talks to."""
    if interface == "embedded":
        with test_pulsar_app(web=False) as app:
            client = build_client_manager(pulsar_app=app, cache=False).get_client(destination_params, "1")
            yield client, app.only_manager
    else:
        with test_pulsar_app() as test_app, server_for_test_app(test_app) as server:
            destination_params = dict(destination_params, url=server.application_url)
            client = build_client_manager(cache=False).get_client(destination_params, "1")
            yield client, test_app.app.pulsar_app.only_manager


def _results_collector_with_failing_collect(exc):
    """Build a minimal ResultsCollector whose output collection raises ``exc``."""
    output_collector = SimpleNamespace(collect_output=lambda *a, **k: (_ for _ in ()).throw(exc))
    client_outputs = SimpleNamespace(output_files=[])
    pulsar_outputs = SimpleNamespace(
        working_directory_contents=[], metadata_directory_contents=[], job_directory_contents=[]
    )
    return ResultsCollector(output_collector, action_mapper=None, client_outputs=client_outputs, pulsar_outputs=pulsar_outputs)


def _http_error(status_code):
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(response=response)


def test_collect_output_tolerates_403_without_failing_job(caplog):
    """A 403 means Galaxy authoritatively refused the upload (e.g. the output
    dataset was purged mid-job). Even for a normally-fatal output type this
    must not fail the job — _collect_output returns without raising, so the
    exception tracker records no failure."""
    rc = _results_collector_with_failing_collect(_http_error(403))
    action = SimpleNamespace(url="http://galaxy.test/api/jobs/1/files?path=/x&file_type=output&job_key=jobkeysecret")
    assert rc._collect_output("output", action, "out1") is False
    # The warning names where the output was going, but not the job key in its query.
    warning = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warning) == 1
    assert "http://galaxy.test/api/jobs/1/files" in warning[0]
    assert "jobkeysecret" not in warning[0]


def test_collect_output_reraises_non_403_for_fatal_output_type():
    rc = _results_collector_with_failing_collect(_http_error(500))
    action = SimpleNamespace(url="http://galaxy.test/api/jobs/1/files?path=/x&file_type=output")
    with pytest.raises(requests.HTTPError):
        rc._collect_output("output", action, "out1")


def test_collect_output_reraises_infra_oserror_for_workdir_output():
    """An infrastructure OSError (e.g. disk full) collecting a working-directory
    output must fail the job rather than be downgraded to an allowed failure."""
    rc = _results_collector_with_failing_collect(OSError("No space left on device"))
    action = SimpleNamespace(path="/pulsar/working/out.dat")
    with pytest.raises(OSError):
        rc._collect_output("output_workdir", action, "out1")


def test_collect_output_tolerates_missing_workdir_output():
    """A missing from_work_dir output (FileNotFoundError) is an expected,
    recoverable condition for a working-directory output, so it is an allowed
    failure and must not raise."""
    rc = _results_collector_with_failing_collect(FileNotFoundError("out.dat"))
    action = SimpleNamespace(path="/pulsar/working/out.dat")
    assert rc._collect_output("output_workdir", action, "out1") is None


def test_collect_output_reraises_transport_error_for_workdir_output():
    """A transport failure staging out a working-directory output must fail the
    job. Downgrading it is how a successful job ends up green in Galaxy with
    zero-length outputs. PulsarClientTransportError is not an OSError, so it has
    to be recognized explicitly."""
    rc = _results_collector_with_failing_collect(
        PulsarClientTransportError(
            code=PulsarClientTransportError.NOT_200, transport_code=500, transport_message="POST failed"
        )
    )
    action = SimpleNamespace(url="http://galaxy.test/api/jobs/1/files?path=/x&file_type=output")
    with pytest.raises(PulsarClientTransportError):
        rc._collect_output("output_workdir", action, "out1")


def test_collect_output_tolerates_403_transport_error_for_workdir_output():
    """The 403 carve-out is keyed on the status code, not the exception class, so
    it applies to a transport error carrying 403 just as it does to a
    requests.HTTPError."""
    rc = _results_collector_with_failing_collect(
        PulsarClientTransportError(code=PulsarClientTransportError.NOT_200, transport_code=403)
    )
    action = SimpleNamespace(url="http://galaxy.test/api/jobs/1/files?path=/x&file_type=output")
    assert rc._collect_output("output_workdir", action, "out1") is False



def _finish_job_with_copied_workdir_output(tmp_path, source_contents, listed=True, **destination_params):
    """Collect one from_work_dir output with the copy action, as an embedded
    runner does. ``listed`` says whether Pulsar's working directory listing
    shows the source. Returns the collection failures and the Galaxy output path."""
    working_directory = tmp_path / "pulsar" / "working"
    working_directory.mkdir(parents=True)
    if source_contents is not None:
        (working_directory / "out.txt").write_text(source_contents)
    output_file = tmp_path / "galaxy" / "dataset_1.dat"
    galaxy_working_directory = tmp_path / "galaxy" / "working"
    client = JobClient({"default_file_action": "copy", **destination_params}, "1", None)
    client_outputs = ClientOutputs(
        working_directory=str(galaxy_working_directory),
        output_files=[str(output_file)],
        work_dir_outputs=[(str(galaxy_working_directory / "out.txt"), str(output_file))],
    )
    pulsar_outputs = PulsarOutputs(["out.txt"] if listed else [], [], [], [])

    def output_path(name, job_id, path_type):
        return {"path": str(working_directory / name)}

    with mock.patch.object(client, "_output_path", side_effect=output_path):
        failures = finish_job(client, "never", True, client_outputs, pulsar_outputs)
    return failures, output_file


def test_collect_workdir_output_retries_until_source_is_visible(tmp_path):
    """The handler's NFS client may not yet see a file the compute node just
    wrote. A missing source is retried, so the output is collected rather than
    left empty."""
    real_copy = client_module.copy
    attempts = []

    def copy_visible_on_second_attempt(source, destination):
        attempts.append(source)
        if len(attempts) == 1:
            raise FileNotFoundError(2, "No such file or directory", source)
        real_copy(source, destination)

    with mock.patch.object(client_module, "copy", side_effect=copy_visible_on_second_attempt), \
            mock.patch.object(time, "sleep") as sleep:
        failures, output_file = _finish_job_with_copied_workdir_output(tmp_path, "tool output")

    assert failures == []
    assert output_file.read_text() == "tool output"
    assert len(attempts) == 2
    sleep.assert_called_once_with(client_util.OUTPUT_COLLECTION_RETRY_SLEEP)


def test_collect_workdir_output_missing_from_listing_is_still_retried(tmp_path):
    """The listing Pulsar returns can miss a file NFS has not shown yet. An exact
    from_work_dir name absent from it is still attempted, and so retried; only a
    glob needs a match in the listing."""
    with mock.patch.object(time, "sleep") as sleep:
        failures, output_file = _finish_job_with_copied_workdir_output(
            tmp_path, None, listed=False, output_collection_retries="2"
        )

    assert failures == []
    assert not output_file.exists()
    assert sleep.call_count == 2


def test_collect_workdir_output_never_visible_is_allowed_failure(tmp_path, caplog):
    """A from_work_dir output still missing after all retries is a tool failure:
    it is downgraded to a warning naming the source, not a job failure."""
    with mock.patch.object(time, "sleep") as sleep:
        # Galaxy's XML job configuration passes destination params as strings.
        failures, output_file = _finish_job_with_copied_workdir_output(
            tmp_path, None, output_collection_retries="2"
        )

    assert failures == []
    assert not output_file.exists()
    assert sleep.call_count == 2
    warning = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warning) == 1
    assert str(tmp_path / "pulsar" / "working" / "out.txt") in warning[0]
    assert str(output_file) in warning[0]


def test_collect_workdir_output_with_negative_retries_is_still_copied(tmp_path):
    """A negative output_collection_retries counts as no retries; the output is
    still copied rather than silently skipped."""
    with mock.patch.object(time, "sleep") as sleep:
        failures, output_file = _finish_job_with_copied_workdir_output(
            tmp_path, "tool output", output_collection_retries="-1"
        )

    assert failures == []
    assert output_file.read_text() == "tool output"
    sleep.assert_not_called()


@pytest.mark.parametrize(
    "source, stray_files, write_output, expected",
    [
        # No match: the output the tool wrote to its regular path is kept.
        ("stray.*.txt", 0, True, "written to output\n"),
        # Exactly one match: it replaces the tool's output.
        ("stray.*.txt", 1, True, "stray 0\n"),
        # Several matches: ambiguous, the tool's output is kept.
        ("stray.*.txt", 2, True, "written to output\n"),
        # No match and no output written: nothing to collect, no failure.
        ("stray.*.txt", 0, False, None),
        # Exact name missing: the tool's output is kept.
        ("stray.0.txt", 0, True, "written to output\n"),
        # Exact name present: it replaces the tool's output.
        ("stray.0.txt", 1, True, "stray 0\n"),
    ],
)
def test_collect_workdir_output_falls_back_to_regular_output(tmp_path, source, stray_files, write_output, expected):
    """A from_work_dir source is copied over the output only if it is one existing
    file, as Galaxy's job script does. Otherwise the output the tool wrote
    itself is collected from the outputs directory."""
    pulsar_directory = tmp_path / "pulsar"
    working_directory = pulsar_directory / "working"
    outputs_directory = pulsar_directory / "outputs"
    working_directory.mkdir(parents=True)
    outputs_directory.mkdir()
    for i in range(stray_files):
        (working_directory / f"stray.{i}.txt").write_text(f"stray {i}\n")
    if write_output:
        (outputs_directory / "dataset_1.dat").write_text("written to output\n")
    output_file = tmp_path / "galaxy" / "dataset_1.dat"
    galaxy_working_directory = tmp_path / "galaxy" / "working"
    client = JobClient({"default_file_action": "copy", "output_collection_retries": "0"}, "1", None)
    client_outputs = ClientOutputs(
        working_directory=str(galaxy_working_directory),
        output_files=[str(output_file)],
        work_dir_outputs=[(str(galaxy_working_directory / source), str(output_file))],
    )
    pulsar_outputs = PulsarOutputs(
        sorted(os.listdir(working_directory)), sorted(os.listdir(outputs_directory)), [], []
    )

    def output_path(name, job_id, path_type):
        directory = outputs_directory if path_type == "output" else working_directory
        return {"path": str(directory / name)}

    with mock.patch.object(client, "_output_path", side_effect=output_path):
        failures = finish_job(client, "never", True, client_outputs, pulsar_outputs)

    assert failures == []
    if expected is None:
        assert not output_file.exists()
    else:
        assert output_file.read_text() == expected


class SourceUrlActionMapper:
    """Give remote transfers the URL their source names, as a mapper that fetches inputs from URLs Galaxy issues does."""

    def __init__(self, action_mapper):
        self.action_mapper = action_mapper

    def action(self, source, type, mapper=None):
        action = self.action_mapper.action(source, type, mapper)
        if source.get("url"):
            action.url = source["url"]
        return action


@pytest.mark.parametrize("action_type", ["remote_transfer", "remote_transfer_tus"])
def test_staging_manifest_omits_remote_transfers_from_source_urls(tmp_path, action_type):
    by_path = tmp_path / "by_path.dat"
    by_url = tmp_path / "by_url.dat"
    by_path.write_text("by path")
    by_url.write_text("by url")
    action_mapper = FileActionMapper(config={
        "default_action": action_type,
        "files_endpoint": "http://galaxy.test/api/jobs/1/files?job_key=x",
    })
    tracker = TransferTracker(
        None,
        PathHelper("/"),
        SourceUrlActionMapper(action_mapper),
        None,
        False,
        RemoteJobDirectory("/pulsar/staging", "1", "/"),
    )
    tracker.handle_transfer_source({"path": str(by_path)}, "input")
    tracker.handle_transfer_source(
        {"path": str(by_url), "url": "http://galaxy.test/api/jobs/1/staging/inputs/dataset/1?sig=x"}, "input"
    )
    assert [action["name"] for action in tracker.remote_staging_actions] == ["by_path.dat", "by_url.dat"]
    assert tracker.remote_transfer_paths == [str(by_path)]
