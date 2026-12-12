"""
DroneNav development environment reset utility.

This utility must never be executed in production.
"""

import os
import signal
import time
import fcntl


def find_navproxy_processes():
  processes = []

  for entry in os.scandir("/proc"):
    if not entry.name.isdigit():
      continue

    pid = int(entry.name)

    try:
      with open(f"/proc/{pid}/cmdline", "rb") as file:
        args = file.read().decode().split("\0")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
      continue

    if "-m" not in args:
      continue

    module_index = args.index("-m") + 1

    if module_index >= len(args):
      continue

    if args[module_index] != "app.navproxy":
      continue

    if "--flight-execution-id" not in args:
      continue

    processes.append(pid)

  return sorted(processes)


def find_scheduler_processes():
  processes = []

  for entry in os.scandir("/proc"):
    if not entry.name.isdigit():
      continue

    pid = int(entry.name)

    try:
      with open(f"/proc/{pid}/cmdline", "rb") as file:
        args = file.read().decode().split("\0")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
      continue

    if "-m" not in args:
      continue

    module_index = args.index("-m") + 1

    if module_index >= len(args):
      continue

    if args[module_index] == "app.services.scheduler_service":
      processes.append(pid)

  return sorted(processes)


def find_cancellable_executions():
  from sqlalchemy import text
  from app.config.database import engine

  with engine.connect() as connection:
    result = connection.execute(
      text("""
        SELECT
          flight_execution_id,
          requested_departure_datetime
        FROM flight_executions
        WHERE requested_departure_datetime IS NOT NULL
          AND flight_termination_datetime IS NULL
          AND root_flight_execution_id IS NULL
          AND execution_status = 'active'
        ORDER BY requested_departure_datetime
      """)
    )

    return [dict(row) for row in result.mappings()]


def cancel_scheduled_executions():
  from app.models.flight_execution_model import (
    cancel_flight_execution,
  )

  cancelled = 0

  for execution in find_cancellable_executions():
    execution_id = execution["flight_execution_id"]

    result = cancel_flight_execution(execution_id)

    if result is not None:
      cancelled += 1
      print(f"Cancelled scheduled FER: {execution_id}")
    else:
      print(f"FER no longer cancellable: {execution_id}")

  return cancelled


def terminate_navproxy_processes():
  for pid in find_navproxy_processes():
    try:
      print(f"Sending SIGTERM to NAVProxy process {pid}")
      os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
      continue

  deadline = time.monotonic() + 30

  while time.monotonic() < deadline:
    if not find_navproxy_processes():
      return True

    time.sleep(1)

  return not find_navproxy_processes()


def force_terminate_navproxy_processes():
  for pid in find_navproxy_processes():
    try:
      print(f"Sending SIGKILL to NAVProxy process {pid}")
      os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
      continue

  deadline = time.monotonic() + 10

  while time.monotonic() < deadline:
    if not find_navproxy_processes():
      return True

    time.sleep(1)

  return not find_navproxy_processes()


def quiesce_flight_executions():
  deadline = time.monotonic() + 120

  while time.monotonic() < deadline:
    cancel_scheduled_executions()

    if not terminate_navproxy_processes():
      if not force_terminate_navproxy_processes():
        raise RuntimeError(
          "Unable to terminate NAVProxy flight processes."
        )

    if find_scheduler_processes():
      time.sleep(1)
      continue

    if find_cancellable_executions():
      continue

    if find_navproxy_processes():
      continue

    return

  raise RuntimeError(
    "Unable to establish a quiescent development environment."
  )


def reset_rse_state():
  from sqlalchemy import text
  from app.config.database import engine

  if (
    find_navproxy_processes()
    or find_scheduler_processes()
    or find_cancellable_executions()
  ):
    raise RuntimeError(
      "RSE reset refused: development environment is not quiescent."
    )

  with engine.begin() as connection:
    intersections = connection.execute(
      text("DELETE FROM intersection_states")
    ).rowcount

    occupancy = connection.execute(
      text("DELETE FROM route_occupancy_state")
    ).rowcount

  print(f"Intersection state records removed: {intersections}")
  print(f"Route occupancy records removed: {occupancy}")


def reset_sitl_sequence():
  state_path = os.path.join(
    os.path.dirname(
      os.path.dirname(
        os.path.dirname(
          os.path.dirname(os.path.abspath(__file__))
        )
      )
    ),
    "tmp",
    "dronenav_sitl_sequence",
  )

  with open(state_path, "a+", encoding="utf-8") as state_file:
    fcntl.flock(state_file, fcntl.LOCK_EX)

    try:
      state_file.seek(0)
      state_file.truncate()
      state_file.write("0")
      state_file.flush()
    finally:
      fcntl.flock(state_file, fcntl.LOCK_UN)

  print("SITL sequence reset to 0")


def main():
  if os.environ.get("FLASK_ENV") != "development":
    raise SystemExit(
      "Reset refused: FLASK_ENV must be development."
    )

  print("DroneNav development reset utility")

  print("Quiescing Flight Executions...")
  quiesce_flight_executions()

  print("Resetting RSE state...")
  reset_rse_state()
  reset_sitl_sequence()

  print("Development reset completed successfully.")



if __name__ == "__main__":
  main()

