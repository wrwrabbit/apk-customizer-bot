import logging
import os
import signal
import sys
import threading
import time
import traceback
from typing import Optional

import config
from models import Order
from worker.application_builder import ApplicationBuilder, BuildResult, application_builder_critical_lock
from worker.failure_tracker import ConsecutiveFailureTracker
from worker.mount_health import is_mount_syscall_lost
from worker.worker_controller_api import WorkerControllerApi

global_current_order: Optional[Order] = None
global_current_sources_only_order: Optional[Order] = None
global_current_order_lock = threading.Lock()

controller_api = WorkerControllerApi(config.WORKER_CONTROLLER_HOST)
failure_tracker = ConsecutiveFailureTracker(config.MAX_CONSECUTIVE_BUILD_FAILURES)
graceful_shutdown = False
stopped_after_failures = False
stopped_sources_only = False


def signal_handler(sig, frame):
    if sig == signal.SIGTERM:
        logging.info('SIGTERM received. The worker will stop as soon as possible.')
        # Wait until critical operations are completed before terminating the worker.
        with application_builder_critical_lock:
            sys.exit(0)
    elif sig == signal.SIGINT:
        logging.info('SIGINT received. The worker will stop after finishing current build if it builds any app.')
        global graceful_shutdown
        graceful_shutdown = True


def process_current_order():
    global global_current_order
    with global_current_order_lock:
        if global_current_order is None:
            return
        current_order = global_current_order

    build_result = ApplicationBuilder(controller_api, current_order).build()
    if build_result != BuildResult.INVALID_ORDER:
        register_build_result(current_order, build_result == BuildResult.SUCCESSFUL)

    with global_current_order_lock:
        global_current_order = None


def process_current_sources_only_order():
    global global_current_sources_only_order
    global stopped_sources_only
    with global_current_order_lock:
        if global_current_sources_only_order is None:
            return
        current_order = global_current_sources_only_order

    build_result = ApplicationBuilder(controller_api, current_order).build()

    with global_current_order_lock:
        if build_result == BuildResult.SOURCES_TOO_LARGE:
            stopped_sources_only = True
            logging.error(
                f"Sources-only processing is paused after 413 Request Entity Too Large "
                f"for order #{current_order.id}. Restart the worker to resume sending sources."
            )
        global_current_sources_only_order = None


def register_build_result(order: Order, successful: bool):
    global stopped_after_failures
    if not failure_tracker.register_result(successful) or stopped_after_failures:
        return
    stopped_after_failures = True
    failure_count = failure_tracker.failure_count
    logging.error(f"The worker is stopped after {failure_count} consecutive build failures. "
                  f"Restart the worker to resume building.")
    try:
        controller_api.send_worker_error(
            f"the worker is stopped after {failure_count} consecutive build failures "
            f"(the last failed order is #{order.id}). "
            f"Investigate the problem and restart the worker to resume building.")
    except Exception as e:
        logging.error(f"During send_worker_error the following exception occurred: {e}")
        traceback.print_exc()


def handle_mount_syscall_lost():
    logging.error("Mount syscalls fail with ENOSYS: sysbox-fs lost this container (probably restarted). "
                  "Exiting so Docker restarts the container.")
    try:
        controller_api.send_worker_error(
            "the worker lost Sysbox mount support (sysbox-fs was probably restarted after the container started); "
            "the worker exits and its container restarts automatically.")
    except Exception as e:
        logging.error(f"During send_worker_error the following exception occurred: {e}")
        traceback.print_exc()


def main():
    logging.basicConfig(format="%(asctime)s %(message)s", level=logging.INFO, stream=sys.stdout)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    global global_current_order
    global global_current_sources_only_order
    logging.info("Build daemon started")
    try:
        os.makedirs(config.TMP_DIR, exist_ok=True)
        while True:
            if stopped_after_failures:
                if graceful_shutdown:
                    sys.exit(0)
                time.sleep(config.WORKER_CHECK_INTERVAL_SEC)
                continue
            controller_api.send_keep_alive()
            with global_current_order_lock:
                if global_current_order is None:
                    if graceful_shutdown: # Shutdown the worker only when current order is None
                        sys.exit(0)
                    if not config.MOCK_BUILD and is_mount_syscall_lost():
                        handle_mount_syscall_lost()
                        sys.exit(1)
                    global_current_order = controller_api.receive_order()
                    thread = threading.Thread(target=process_current_order)
                    thread.start()
                if config.ALLOW_BUILD_SOURCES_ONLY and not stopped_sources_only and global_current_sources_only_order is None:
                    global_current_sources_only_order = controller_api.receive_sources_only_order()
                    thread = threading.Thread(target=process_current_sources_only_order)
                    thread.start()
            time.sleep(config.WORKER_CHECK_INTERVAL_SEC)
    except Exception as e:
        logging.error(f"During main the following exception occurred: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    main()
