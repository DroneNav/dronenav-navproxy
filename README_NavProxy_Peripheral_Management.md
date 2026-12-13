# NAVProxy Peripheral Management

## Overview

The Peripheral Manager provides asynchronous control and monitoring of installed aircraft peripherals independently of NAVProxy's primary flight-control connection. Applications submit named peripheral operations rather than constructing native flight-controller commands.

## Architecture

The Peripheral Manager is owned by the NAVProxy process. It loads the installed peripheral configuration for the aircraft associated with the owning Flight. Peripheral communication and external operation request processing run independently of the flight execution loop.

| Component | Responsibility |
| --- | --- |
| `peripheral/lifecycle.py` | Initialize the manager and control worker. |
| `peripheral/manager.py` | Coordinate configuration, communication, discovery and operation lifecycle. |
| `peripheral/configuration_loader.py` | Load installed peripheral configuration and profiles. |
| `peripheral/communication.py` | Establish the independent MAVLink connection and identify the target flight controller. |
| `peripheral/transport_writer.py` | Perform controlled native packet transmission. |
| `peripheral/discovery.py` | Maintain peripheral availability and verification evidence. |
| `peripheral/operation_processor.py` | Validate, resolve and compile operation requests. |
| `peripheral/acknowledgment.py` | Correlate command acknowledgments with outstanding operations. |
| `peripheral/message_evidence.py` | Resolve and match message-based evidence. |
| `peripheral/control_worker.py` | Process external requests and publish terminal operation results. |
| `peripheral/control_consumer.py` | Maintain the independent RabbitMQ connection and messaging interface. |
| `peripheral/message_handler.py` | Validate request messages and format result messages. |

## Process lifecycle

The NAVProxy launcher initializes the Peripheral Manager and starts its control worker before invoking scheduled or reusable flight execution. The same manager instance remains associated with the process throughout a scheduled multi-leg VIA flight, including intermediate ground holding periods. The external control interface retains the root Flight Execution Record (FER) identity across legs.

At process shutdown, NAVProxy stops the peripheral control worker before stopping the Peripheral Manager. Peripheral operation processing does not require Drupal participation.

## Configuration and communication

Peripheral installations are associated with registered aircraft. Declarative peripheral profiles describe supported operations, parameters, runtime policies and verification requirements. Installation parameters provide aircraft-specific configuration.

The independent peripheral connection is configured through `DRONENAV_PERIPHERAL_CONNECTION`. NAVProxy also uses its peripheral source system and component settings when establishing the connection. The primary flight-control connection remains separate.

The current implementation uses MAVLink 2.0 over nonblocking TCP for peripheral command transmission. The Peripheral Manager identifies the flight controller using heartbeat messages and monitors communication availability. It manages peripheral communication recovery independently of the primary flight-control connection.

## Operation processing

Applications identify the installed peripheral and the requested named operation. The manager validates installation eligibility, availability, verification status, operation parameters and compatibility with outstanding operations. Declarative operation definitions and command metadata are used to resolve and compile the native command, which is currently emitted as `COMMAND_LONG`.

The manager tracks operation progress, correlates acknowledgments, evaluates completion evidence and applies the configured timeout and retry policies. Uncertain transmission outcomes are distinguished from operations that cannot be transmitted. Operation identifiers support duplicate-request detection within the manager's lifetime.

Safety-critical peripheral operations require positive peripheral verification and independent completion evidence through reported state or events. An acknowledgment alone is insufficient for such operations. These requirements govern peripheral operation eligibility and completion; they do not themselves constitute flight authorization or flight failsafe policy.

## External control interface

External applications communicate with the Peripheral Manager through RabbitMQ. Each control worker owns its connection and channel.

| Property | Value |
| --- | --- |
| Request exchange | `dronenav.control` |
| Request routing key | `peripheral.<root_fer_id>` |
| Request queue | `dronenav.peripheral.<root_fer_id>` |
| Result exchange | `dronenav.telemetry` |
| Result routing key | `peripheral.result.<root_fer_id>` |

The request queue is durable, with a queue expiration setting of 86,400,000 milliseconds. Requests are manually acknowledged following successful submission to the manager. This acknowledgment indicates request handling, not physical operation completion.

### Operation request

```json
{
  "message_type": "peripheral.operation.request",
  "flight_execution_id": "<root FER UUID>",
  "payload": {
    "operation_id": "<operation UUID>",
    "aircraft_peripheral_id": "<installed peripheral UUID>",
    "operation_name": "activate",
    "operation_parameters": {},
    "requested_at": "2026-12-13T10:00:00Z"
  }
}
```

The operation and its parameters must be supported by the installed peripheral profile. The request timestamp must include a timezone. Applications should establish their result queue and binding before submitting requests.

### Operation result

```json
{
  "message_type": "peripheral.operation.result",
  "flight_execution_id": "<root FER UUID>",
  "payload": {
    "operation_id": "<operation UUID>",
    "aircraft_peripheral_id": "<installed peripheral UUID>",
    "operation_name": "activate",
    "status": "completed",
    "requested_at": "2026-12-13T10:00:00Z",
    "transmitted_at": "2026-12-13T10:00:00.100Z",
    "acknowledged_at": "2026-12-13T10:00:00.400Z",
    "completed_at": "2026-12-13T10:00:00.400Z",
    "finished_at": "2026-12-13T10:00:00.400Z",
    "attempt_count": 1,
    "diagnostic_message": null
  }
}
```

This illustrative result represents an acknowledgment-based operation. Actual timestamps and terminal status depend on the operation outcome and completion policy. Unavailable timestamps are represented by `null`. Result messages use persistent RabbitMQ delivery mode; applications correlate results using `operation_id`.

## Platform baseline

The implementation was developed and tested using the June 2026 ArduPilot source snapshot. Command resolution is metadata-driven, separating named peripheral operations from native command emission. PX4 compatibility has not yet been validated.

## Development testing

From the DroneNav API project root, run the NAVProxy regression suite:

```bash
python -m unittest discover \
    -s app/navproxy/tooling/tests \
    -p '*_regression.py'
```

An external RabbitMQ test utility is available for submitting a supported operation to an active NAVProxy process:

```bash
python -m app.navproxy.tooling.test_peripheral_control \
    --flight-execution-id <root-fer-id> \
    --aircraft-peripheral-id <installed-peripheral-id> \
    --operation activate
```

Use a test aircraft and a peripheral installation that supports the requested operation. The utility exercises the external request and result interface without bypassing the normal flight execution lifecycle.

