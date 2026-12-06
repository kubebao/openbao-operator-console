#!/usr/bin/env python3
"""Check that the hosted rehearsal cannot adopt or remove caller resources."""

import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("qualification", Path(__file__).with_name("qualify-compose-postgres.py"))
qualification = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(qualification)


class OwnershipTests(unittest.TestCase):
    def test_refuses_a_laptop_before_running_commands(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(qualification, "command") as command:
            with self.assertRaises(RuntimeError):
                qualification.require_hosted()
            command.assert_not_called()

    def test_accepts_only_disposable_hosted_linux(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux"}):
            qualification.require_hosted()
            os.environ["RUNNER_ENVIRONMENT"] = "self-hosted"
            with self.assertRaises(RuntimeError):
                qualification.require_hosted()

    def rehearsal(self):
        rehearsal = qualification.Rehearsal.__new__(qualification.Rehearsal)
        rehearsal.identity = "owned"
        rehearsal.containers = ["owned-container"]
        rehearsal.volumes = ["owned-volume"]
        return rehearsal

    def test_refuses_foreign_container(self):
        response = json.dumps([{"Config": {"Labels": {qualification.LABEL: "someone-else"}}}]).encode()
        with patch.object(qualification, "command", return_value=response) as command:
            with self.assertRaises(RuntimeError):
                self.rehearsal().cleanup()
            self.assertEqual(command.call_args_list, [unittest.mock.call("docker", "inspect", "owned-container")])

    def test_refuses_foreign_volume(self):
        rehearsal = self.rehearsal()
        rehearsal.containers = []
        response = json.dumps([{"Labels": {qualification.LABEL: "someone-else"}}]).encode()
        with patch.object(qualification, "command", return_value=response) as command:
            with self.assertRaises(RuntimeError):
                rehearsal.cleanup()
            self.assertEqual(command.call_args_list, [unittest.mock.call("docker", "volume", "inspect", "owned-volume")])

    def test_removes_only_created_owned_resources(self):
        responses = [json.dumps([{"Config": {"Labels": {qualification.LABEL: "owned"}}}]).encode(), b"",
                     json.dumps([{"Labels": {qualification.LABEL: "owned"}}]).encode(), b""]
        with patch.object(qualification, "command", side_effect=responses) as command:
            self.rehearsal().cleanup()
            self.assertEqual(command.call_args_list, [
                unittest.mock.call("docker", "inspect", "owned-container"),
                unittest.mock.call("docker", "rm", "--force", "owned-container"),
                unittest.mock.call("docker", "volume", "inspect", "owned-volume"),
                unittest.mock.call("docker", "volume", "rm", "owned-volume"),
            ])


if __name__ == "__main__":
    unittest.main()
