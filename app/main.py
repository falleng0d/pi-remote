from __future__ import annotations

import logging
import signal
from concurrent import futures

import grpc

import execute
import input_pb2_grpc
from config_service import ConfigService
from input_backend import InputBackend
from input_backend import KarabinerBackend
from input_backend import UsbGadgetBackend
from input_service import HidKeyboardService
from input_service import HidMouseService
from input_service import InputService
from server import InputMethodsService

root_logger = logging.getLogger()
root_logger.propagate = True

# log to stdout if INFO or higher and stderr if WARNING or higher
stdout_logger = logging.StreamHandler()
stdout_logger.addFilter(lambda record: record.levelno >= logging.WARNING)
stdout_logger.setLevel(logging.INFO)

stderr_logger = logging.StreamHandler()
stderr_logger.setLevel(0)
stderr_logger.addFilter(lambda record: record.levelno < logging.WARNING)

formatter = logging.Formatter('[%(asctime)s][%(levelname)s][%(name)s]: %(message)s')
stdout_logger.setFormatter(formatter)
stderr_logger.setFormatter(formatter)

root_logger.addHandler(stdout_logger)
root_logger.addHandler(stderr_logger)


def _noop(*args, **kwargs):
    pass


def _raise_keyboard_interrupt(*_args):
    raise KeyboardInterrupt


def build_backend(config_service: ConfigService, logger: logging.Logger) -> InputBackend:
    if config_service.output_backend == 'karabiner':
        logger.info('Using Karabiner input backend')
        return KarabinerBackend(
            helper_command=config_service.karabiner_helper_command,
            logger=logger,
            device_hash=config_service.karabiner_device_hash,
        )
    logger.info('Using USB gadget input backend')
    return UsbGadgetBackend(
        keyboard_path=config_service.keyboard_path,
        mouse_path=config_service.mouse_path,
        media_path=config_service.media_path,
        logger=logger,
    )


def server_address(
    host: str | None,
    port: int | None,
    output_backend: str | None,
    karabiner_allow_remote: bool | None,
) -> str:
    host = host or '0.0.0.0'
    port = port or 9036
    if output_backend == 'karabiner' and not karabiner_allow_remote:
        host = '127.0.0.1'
    elif host == '0.0.0.0':
        host = '[::]'
    return f'{host}:{port}'


if __name__ == '__main__':
    logger = logging.getLogger(__name__)
    logger.setLevel(logging.INFO)

    # warm up processes
    execute.with_timeout_t(_noop, timeout_in_seconds=1)

    thread_pool = futures.ThreadPoolExecutor(max_workers=10)
    server = grpc.server(thread_pool)

    config_service = ConfigService(logger=logging.getLogger(__name__))

    backend = build_backend(config_service, logging.getLogger(__name__))
    backend.start()

    hid_service = HidKeyboardService(
        backend=backend,
        logger=logging.getLogger(__name__),
    )

    mouse_hid_service = HidMouseService(
        config_service=config_service,
        backend=backend,
        logger=logging.getLogger(__name__),
    )

    input_service = InputService(
        hid_service=hid_service,
        mouse_service=mouse_hid_service,
        config_service=config_service,
        logger=logging.getLogger(__name__),
    )

    if config_service.is_debug:
        root_logger.setLevel(logging.DEBUG)
        logger.setLevel(logging.DEBUG)
    else:
        root_logger.setLevel(logging.INFO)
        logger.setLevel(logging.INFO)

    input_pb2_grpc.add_InputMethodsServicer_to_server(
        InputMethodsService(
            config_service=config_service,
            input_service=input_service,
            logger=logging.getLogger(__name__),
        ),
        server,
    )

    address = server_address(
        host=config_service.host,
        port=config_service.port,
        output_backend=config_service.output_backend,
        karabiner_allow_remote=config_service.karabiner_allow_remote,
    )
    logger.info(f'Starting server on {address}')

    server.add_insecure_port(address)
    server.start()

    # LaunchDaemon shutdown sends SIGTERM; treat it like Ctrl-C so cleanup runs.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)

    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        pass
    finally:
        logger.info('Shutting down server')
        server.stop(0).wait()
        thread_pool.shutdown(wait=True)
        try:
            hid_service.unpress_all_keys()
        except Exception:  # pylint: disable=broad-except
            logger.warning('Failed to release keys during shutdown', exc_info=True)
        backend.close()
        logger.info('Server stopped')
