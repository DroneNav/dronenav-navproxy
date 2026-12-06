"""Regression tests for declarative peripheral runtime policies."""

from __future__ import annotations

import unittest

from pathlib import Path

from app.navproxy.peripheral.profile_validator import (
    PeripheralProfileValidationError,
    validate_profile,
)
from app.navproxy.peripheral.runtime_policy_validator import (
    validate_discovery,
    validate_verification,
    validate_runtime_policy,
)
from app.navproxy.peripheral.profile_loader import (
    resolve_profile,
)
from app.navproxy.tooling.compile_command import (
    load_yaml_file,
)


class RuntimePolicyRegressionTests(unittest.TestCase):

    def setUp(self) -> None:
        self.installation_definitions = {
            "channel": {
                "type": "integer",
                "required": True,
                "minimum": 0,
            },
        }

        self.operation_definitions = {
            "state": {
                "type": "integer",
                "required": True,
                "minimum": 0,
                "maximum": 1,
            },
        }

        self.operation_names = {
            "activate",
            "deactivate",
            "set_state",
        }

    def test_communication_interface_discovery(self) -> None:
        validate_discovery(
            {"mechanism": "communication_interface"},
            self.installation_definitions,
        )

    def test_unsupported_discovery_mechanism(self) -> None:
        with self.assertRaises(PeripheralProfileValidationError):
            validate_discovery(
                {"mechanism": "unsupported"},
                self.installation_definitions,
            )

    def test_no_physical_verification(self) -> None:
        validate_verification(
            {"mechanism": "none"},
            self.installation_definitions,
        )

    def test_unsupported_verification_mechanism(self) -> None:
        with self.assertRaises(PeripheralProfileValidationError):
            validate_verification(
                {"mechanism": "unsupported"},
                self.installation_definitions,
            )

    def test_acknowledgment_completion(self) -> None:
        validate_runtime_policy(
            {
                "completion": {
                    "mechanism": "acknowledgment",
                },
                "acknowledgment_timeout_seconds": 5,
            },
            self.operation_names,
            self.installation_definitions,
            self.operation_definitions,
            "Test operation",
        )

    def build_message_policy(self) -> dict:
        return {
            "mechanism": "message",
            "evidence": {
                "message_type": "EXAMPLE_STATUS",
                "match": {
                    "channel": {
                        "source": "installation",
                        "parameter": "channel",
                    },
                    "healthy": {
                        "source": "constant",
                        "value": 1,
                    },
                },
            },
            "maximum_age_seconds": 10,
        }

    def test_message_discovery(self) -> None:
        validate_discovery(
            self.build_message_policy(),
            self.installation_definitions,
        )

    def test_message_verification(self) -> None:
        validate_verification(
            self.build_message_policy(),
            self.installation_definitions,
        )

    def test_missing_message_type(self) -> None:
        policy = self.build_message_policy()
        del policy["evidence"]["message_type"]

        with self.assertRaises(PeripheralProfileValidationError):
            validate_discovery(
                policy,
                self.installation_definitions,
            )

    def test_empty_message_match(self) -> None:
        policy = self.build_message_policy()
        policy["evidence"]["match"] = {}

        with self.assertRaises(PeripheralProfileValidationError):
            validate_verification(
                policy,
                self.installation_definitions,
            )

    def test_undefined_installation_reference(self) -> None:
        policy = self.build_message_policy()
        policy["evidence"]["match"]["channel"]["parameter"] = (
            "undefined"
        )

        with self.assertRaises(PeripheralProfileValidationError):
            validate_verification(
                policy,
                self.installation_definitions,
            )

    def test_operation_reference_in_verification(self) -> None:
        policy = self.build_message_policy()
        policy["evidence"]["match"]["healthy"] = {
            "source": "operation",
            "parameter": "state",
        }

        with self.assertRaises(PeripheralProfileValidationError):
            validate_verification(
                policy,
                self.installation_definitions,
            )

    def test_invalid_evidence_constant(self) -> None:
        policy = self.build_message_policy()
        policy["evidence"]["match"]["healthy"]["value"] = []

        with self.assertRaises(PeripheralProfileValidationError):
            validate_verification(
                policy,
                self.installation_definitions,
            )

    def test_invalid_evidence_maximum_age(self) -> None:
        for value in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(value=value):
                policy = self.build_message_policy()
                policy["maximum_age_seconds"] = value

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    validate_verification(
                        policy,
                        self.installation_definitions,
                    )

    def build_completion_policy(
        self,
        mechanism: str,
    ) -> dict:
        return {
            "completion": {
                "mechanism": mechanism,
                "evidence": {
                    "message_type": "EXAMPLE_STATUS",
                    "match": {
                        "channel": {
                            "source": "installation",
                            "parameter": "channel",
                        },
                        "state": {
                            "source": "operation",
                            "parameter": "state",
                        },
                    },
                },
            },
            "acknowledgment_timeout_seconds": 5,
            "completion_timeout_seconds": 15,
        }

    def validate_test_runtime_policy(
        self,
        policy: dict,
    ) -> None:
        validate_runtime_policy(
            policy,
            self.operation_names,
            self.installation_definitions,
            self.operation_definitions,
            "Test operation",
        )

    def test_reported_state_completion(self) -> None:
        self.validate_test_runtime_policy(
            self.build_completion_policy("reported_state")
        )

    def test_event_completion(self) -> None:
        self.validate_test_runtime_policy(
            self.build_completion_policy("event")
        )

    def test_unsupported_completion_mechanism(self) -> None:
        policy = self.build_completion_policy("unsupported")

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_missing_completion_evidence(self) -> None:
        for mechanism in ("reported_state", "event"):
            with self.subTest(mechanism=mechanism):
                policy = self.build_completion_policy(mechanism)
                del policy["completion"]["evidence"]

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)

    def test_undefined_operation_reference(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["completion"]["evidence"]["match"]["state"][
            "parameter"
        ] = "undefined"

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_missing_completion_timeout(self) -> None:
        for mechanism in ("reported_state", "event"):
            with self.subTest(mechanism=mechanism):
                policy = self.build_completion_policy(mechanism)
                del policy["completion_timeout_seconds"]

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)

    def test_invalid_completion_timeout(self) -> None:
        for value in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(value=value):
                policy = self.build_completion_policy(
                    "reported_state"
                )

                policy["completion_timeout_seconds"] = value

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)

    def test_unnecessary_completion_timeout(self) -> None:
        policy = {
            "completion": {
                "mechanism": "acknowledgment",
            },
            "acknowledgment_timeout_seconds": 5,
            "completion_timeout_seconds": 15,
        }

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_invalid_acknowledgment_timeout(self) -> None:
        for value in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(value=value):
                policy = self.build_completion_policy(
                    "reported_state"
                )

                policy["acknowledgment_timeout_seconds"] = value

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)


    def test_retries_disabled(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["retry"] = {
            "maximum_retries": 0,
        }

        self.validate_test_runtime_policy(policy)

    def test_retries_enabled(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["retry"] = {
            "maximum_retries": 2,
            "interval_seconds": 3,
        }

        self.validate_test_runtime_policy(policy)

    def test_indeterminate_retry_authorized(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["retry"] = {
            "maximum_retries": 2,
            "interval_seconds": 3,
            "allow_indeterminate_retry": True,
        }

        self.validate_test_runtime_policy(policy)

    def test_invalid_maximum_retries(self) -> None:
        for value in (-1, True, 1.5, "2", None):
            with self.subTest(value=value):
                policy = self.build_completion_policy(
                    "reported_state"
                )

                policy["retry"] = {
                    "maximum_retries": value,
                    "interval_seconds": 3,
                }

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)

    def test_missing_retry_interval(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["retry"] = {
            "maximum_retries": 2,
        }

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_invalid_retry_interval(self) -> None:
        for value in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(value=value):
                policy = self.build_completion_policy(
                    "reported_state"
                )

                policy["retry"] = {
                    "maximum_retries": 2,
                    "interval_seconds": value,
                }

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)

    def test_invalid_indeterminate_retry_flag(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["retry"] = {
            "maximum_retries": 2,
            "interval_seconds": 3,
            "allow_indeterminate_retry": "true",
        }

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_indeterminate_retry_with_retries_disabled(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["retry"] = {
            "maximum_retries": 0,
            "allow_indeterminate_retry": True,
        }

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)


    def test_valid_incompatible_operations(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["incompatible_operations"] = [
            "activate",
            "deactivate",
        ]

        self.validate_test_runtime_policy(policy)

    def test_empty_incompatible_operations(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["incompatible_operations"] = []

        self.validate_test_runtime_policy(policy)

    def test_undefined_incompatible_operation(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["incompatible_operations"] = [
            "undefined",
        ]

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_duplicate_incompatible_operation(self) -> None:
        policy = self.build_completion_policy("reported_state")

        policy["incompatible_operations"] = [
            "activate",
            "activate",
        ]

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_runtime_policy(policy)

    def test_invalid_incompatible_operations_type(self) -> None:
        for value in ("activate", {}, None, True):
            with self.subTest(value=value):
                policy = self.build_completion_policy(
                    "reported_state"
                )

                policy["incompatible_operations"] = value

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)

    def test_invalid_incompatible_operation_name(self) -> None:
        for value in ("", 1, None, True):
            with self.subTest(value=value):
                policy = self.build_completion_policy(
                    "reported_state"
                )

                policy["incompatible_operations"] = [value]

                with self.assertRaises(
                    PeripheralProfileValidationError
                ):
                    self.validate_test_runtime_policy(policy)


class RuntimePolicyIntegrationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        metadata_path = (
            Path(__file__).resolve().parents[1]
            / "metadata"
            / "mavlink_commands.yaml"
        )

        cls.command_metadata = load_yaml_file(metadata_path)

    def setUp(self) -> None:
        self.profile = resolve_profile(
            "generic_relay",
            "1.0.0",
        )

    def validate_test_profile(self) -> None:
        validate_profile(
            profile=self.profile,
            command_metadata=self.command_metadata,
        )

    def test_generic_relay_runtime_profile(self) -> None:
        self.validate_test_profile()

    def test_profile_without_runtime_policies(self) -> None:
        del self.profile["discovery"]
        del self.profile["verification"]

        for operation in self.profile["operations"].values():
            del operation["runtime"]

        self.validate_test_profile()


    def build_message_policy(self) -> dict:
        return {
            "mechanism": "message",
            "evidence": {
                "message_type": "EXAMPLE_STATUS",
                "match": {
                    "channel": {
                        "source": "installation",
                        "parameter": "relay_number",
                    },
                },
            },
            "maximum_age_seconds": 10,
        }

    def test_profile_message_discovery(self) -> None:
        self.profile["discovery"] = self.build_message_policy()

        self.validate_test_profile()

    def test_profile_message_verification(self) -> None:
        self.profile["verification"] = self.build_message_policy()

        self.validate_test_profile()

    def test_profile_invalid_discovery_reference(self) -> None:
        policy = self.build_message_policy()

        policy["evidence"]["match"]["channel"]["parameter"] = (
            "undefined"
        )

        self.profile["discovery"] = policy

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_profile()

    def test_profile_invalid_verification_reference(self) -> None:
        policy = self.build_message_policy()

        policy["evidence"]["match"]["channel"]["parameter"] = (
            "undefined"
        )

        self.profile["verification"] = policy

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_profile()


    def build_operation_runtime_policy(
        self,
        mechanism: str,
    ) -> dict:
        return {
            "completion": {
                "mechanism": mechanism,
                "evidence": {
                    "message_type": "EXAMPLE_STATUS",
                    "match": {
                        "channel": {
                            "source": "installation",
                            "parameter": "relay_number",
                        },
                        "state": {
                            "source": "constant",
                            "value": 1,
                        },
                    },
                },
            },
            "acknowledgment_timeout_seconds": 5,
            "completion_timeout_seconds": 15,
        }

    def test_profile_reported_state_completion(self) -> None:
        self.profile["operations"]["activate"]["runtime"] = (
            self.build_operation_runtime_policy("reported_state")
        )

        self.validate_test_profile()

    def test_profile_event_completion(self) -> None:
        self.profile["operations"]["activate"]["runtime"] = (
            self.build_operation_runtime_policy("event")
        )

        self.validate_test_profile()

    def test_profile_invalid_completion_reference(self) -> None:
        policy = self.build_operation_runtime_policy(
            "reported_state"
        )

        policy["completion"]["evidence"]["match"]["channel"][
            "parameter"
        ] = "undefined"

        self.profile["operations"]["activate"]["runtime"] = policy

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_profile()

    def test_profile_missing_completion_timeout(self) -> None:
        policy = self.build_operation_runtime_policy("event")

        del policy["completion_timeout_seconds"]

        self.profile["operations"]["activate"]["runtime"] = policy

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_profile()

    def test_profile_invalid_operation_compatibility(self) -> None:
        runtime = self.profile["operations"]["activate"]["runtime"]

        runtime["incompatible_operations"] = ["undefined"]

        with self.assertRaises(PeripheralProfileValidationError):
            self.validate_test_profile()


