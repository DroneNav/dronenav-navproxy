"""Command-line launcher for NAVProxy."""

from __future__ import annotations

import argparse
import logging
import signal

from .execution_dispatcher import run_navproxy_process
from .reusable_execution_service import run_reusable_navproxy_process
from .settings import DEFAULT_FLIGHT_SECONDS, DEFAULT_PREFLIGHT_SECONDS
from .peripheral.lifecycle import (
    initialize_peripheral_manager,
    initialize_peripheral_control_worker,
)
from .exceptions import NavproxyShutdown

from app.services.flight_plan_notification_service import (
    drain_pending_notifications,
)


def _parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the DroneNav NAVProxy flight process.",
    )
    parser.add_argument(
        "--flight-execution-id",
        required=True,
        help="Flight Execution UUID.",
    )
    parser.add_argument(
        "--flight-id",
        required=True,
        help="Flight UUID created during claim.",
    )
    parser.add_argument(
        "--connection",
        default=None,
        help="MAVLink endpoint. Defaults to the configured connection.",
    )
    parser.add_argument(
        "--preflight-seconds",
        type=int,
        default=DEFAULT_PREFLIGHT_SECONDS,
        help=f"Pre-flight wait in seconds. Default: {DEFAULT_PREFLIGHT_SECONDS}.",
    )
    parser.add_argument(
        "--flight-seconds",
        type=int,
        default=DEFAULT_FLIGHT_SECONDS,
        help=f"In-flight wait in seconds. Default: {DEFAULT_FLIGHT_SECONDS}.",
    )
    parser.add_argument(
        "--execution-mode",
        choices=("scheduled", "reusable"),
        default="scheduled",
        help="NAVProxy execution profile. Default: scheduled.",
    )
    return parser.parse_args()


def handle_shutdown_signal(signum, frame):
    logging.warning(
        "NAVProxy received termination signal %s",
        signal.Signals(signum).name,
    )

    for shutdown_signal in (
        signal.SIGINT,
        signal.SIGTERM,
        signal.SIGHUP,
        signal.SIGQUIT,
    ):
        signal.signal(
            shutdown_signal,
            signal.SIG_IGN,
        )

    raise NavproxyShutdown(
        f"NAVProxy terminated by signal {signum}"
    )


def main() -> None:

    for shutdown_signal in (
        signal.SIGINT,
        signal.SIGTERM,
        signal.SIGHUP,
        signal.SIGQUIT,
    ):
        signal.signal(
            shutdown_signal,
            handle_shutdown_signal,
        )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    logging.getLogger("app.navproxy.execution_dispatcher").setLevel(logging.DEBUG)
    logging.getLogger("pika").setLevel(logging.WARNING)

    arguments = _parse_arguments()

    peripheral_manager = None
    peripheral_control_worker = None

    try:
        peripheral_manager = initialize_peripheral_manager(
            flight_id=arguments.flight_id,
        )

        if peripheral_manager is not None:
            previous_signal_mask = signal.pthread_sigmask(
                signal.SIG_BLOCK,
                {
                    signal.SIGINT,
                    signal.SIGTERM,
                    signal.SIGHUP,
                    signal.SIGQUIT,
                },
            )

            try:
                peripheral_manager.start()
                peripheral_control_worker = (
                    initialize_peripheral_control_worker(
                        flight_execution_id=(
                            arguments.flight_execution_id
                        ),
                        manager=peripheral_manager,
                    )
                )

                peripheral_control_worker.start()
            except NavproxyShutdown:
                raise

            except Exception:
                logging.exception(
                    "Peripheral Manager startup failed."
                )

            finally:
                signal.pthread_sigmask(
                    signal.SIG_SETMASK,
                    previous_signal_mask,
                )

        if arguments.execution_mode == "reusable":
            run_reusable_navproxy_process(
                flight_execution_id=arguments.flight_execution_id,
                flight_id=arguments.flight_id,
                preflight_seconds=arguments.preflight_seconds,
                flight_seconds=arguments.flight_seconds,
                peripheral_manager=peripheral_manager,
            )
        else:
            run_navproxy_process(
                flight_execution_id=arguments.flight_execution_id,
                flight_id=arguments.flight_id,
                preflight_seconds=arguments.preflight_seconds,
                flight_seconds=arguments.flight_seconds,
                connection_string=arguments.connection,
                peripheral_manager=peripheral_manager,
            )

    finally:
        for shutdown_signal in (
            signal.SIGINT,
            signal.SIGTERM,
            signal.SIGHUP,
            signal.SIGQUIT,
        ):
            signal.signal(
                shutdown_signal,
                signal.SIG_IGN,
            )

        if peripheral_control_worker is not None:
            try:
                peripheral_control_worker.stop()

            except Exception:
                logging.exception(
                    "Peripheral Control Worker shutdown failed."
                )

        if peripheral_manager is not None:
            try:
                peripheral_manager.stop()

            except Exception:
                logging.exception(
                    "Peripheral Manager shutdown failed."
                )

        drain_pending_notifications()


if __name__ == "__main__":
    main()

