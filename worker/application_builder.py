import logging
import os
import shutil
import subprocess
import threading
import traceback
from enum import Enum
from os.path import abspath
from typing import Optional

import config
import utils
from models import Order
from worker.configure_build import BuildConfigurator, InvalidOrderError
from worker.worker_controller_api import RequestEntityTooLargeError, WorkerControllerApi


application_builder_critical_lock = threading.Lock()
MAX_STDOUT_CHARS = 20 * 1024
MAX_STDERR_CHARS = 50 * 1024


class BuildResult(Enum):
    SUCCESSFUL = "successful"
    FAILED = "failed"
    INVALID_ORDER = "invalid_order"
    SOURCES_TOO_LARGE = "sources_too_large"


class ApplicationBuilder:
    def __init__(self, controller_api: WorkerControllerApi, order: Order):
        self.controller_api = controller_api
        self.order = order

    def build(self) -> BuildResult:
        try:
            BuildConfigurator.validate_order(self.order)
        except InvalidOrderError as e:
            self.handle_failed_build(e)
            return BuildResult.INVALID_ORDER
        try:
            if not self.order.sources_only:
                logging.info(f"Starting build for order #{self.order.id}")
            else:
                logging.info(f"Starting build for SOURCES #{self.order.id}")
            self.recreate_order_dir()
            self.configure_build()

            if not self.order.sources_only:
                self.run_build_script()
            else:
                self.make_sources_archive()

            if self.is_successful_build():
                self.handle_successful_build()
                result = BuildResult.SUCCESSFUL
            else:
                self.handle_failed_build()
                result = BuildResult.FAILED
            self.remove_order_dir()
            return result
        except RequestEntityTooLargeError as e:
            self.handle_failed_build(e)
            self.remove_order_dir()
            return BuildResult.SOURCES_TOO_LARGE
        except Exception as e:
            self.handle_failed_build(e)
            self.remove_order_dir()
            return BuildResult.FAILED

    def recreate_order_dir(self):
        order_dir = self.make_order_dir_path()
        if os.path.isdir(order_dir):
            shutil.rmtree(order_dir, ignore_errors=True)
        os.makedirs(order_dir)

    def make_order_dir_path(self) -> str:
        return utils.make_order_building_dir_path(self.order.id)

    def configure_build(self):
        if config.MOCK_BUILD and not self.order.sources_only:
            return
        args = [
            abspath(self.make_order_dir_path()),
        ]
        env = os.environ | {
            "REPO_URL": config.REPO_URL,
            "REPO_BRANCH": config.REPO_BRANCH,
            "GITHUB_TOKEN": config.GITHUB_TOKEN,
        }
        with application_builder_critical_lock: # Wait until the repo is updated before terminating the worker.
            try:
                self.run_script("copy_repo.sh", args, cwd=abspath(config.DATA_DIR), env=env)
            except subprocess.CalledProcessError:
                repo_path = os.path.join(config.DATA_DIR, "Partisan-Telegram-Android")
                shutil.rmtree(repo_path, ignore_errors=True)
                raise
        BuildConfigurator.configure_build(self.order)

    def run_build_script(self):
        if config.MOCK_BUILD:
            args = [
                str(self.need_mock_error())
            ]
            self.run_script("mock_build.sh", args, cwd=abspath(self.make_order_dir_path()))
        else:
            args = [
                os.path.join(abspath(self.make_order_dir_path()), "Partisan-Telegram-Android"),
                self.build_docker_image_name()
            ]
            self.run_script("build.sh", args, cwd=abspath(self.make_order_dir_path()))

    def build_docker_image_name(self) -> str:
        return f"{config.BUILD_DOCKER_IMAGE_NAME}-{self.order.id}"

    def run_script(self, script: str, args: list[str], cwd: str, env: Optional[dict] = None):
        subprocess.run(
            [
                "/bin/sh",
                abspath(os.path.join("scripts", script)),
                *args
            ],
            check=True,
            capture_output=True,
            cwd=cwd,
            encoding="utf-8",
            env=env,
        )

    def need_mock_error(self) -> bool:
        if config.MOCK_BUILD:
            return "error" in self.order.app_id and self.order.build_attempts == 0
        else:
            return False

    def make_sources_archive(self):
        order_dir = self.make_order_dir_path()
        sources_dir = os.path.join(order_dir, "Partisan-Telegram-Android")

        self.remove_git_metadata(sources_dir)
        os.remove(os.path.join(sources_dir, "TMessagesProj/config/release.keystore"))

        shutil.make_archive(os.path.join(order_dir, "sources"), 'zip', sources_dir)

    @staticmethod
    def remove_git_metadata(sources_dir: str):
        for root, dirs, files in os.walk(sources_dir):
            if ".git" in dirs:
                shutil.rmtree(os.path.join(root, ".git"), ignore_errors=False)
                dirs.remove(".git")
            if ".git" in files:
                os.remove(os.path.join(root, ".git"))

    def is_successful_build(self):
        return os.path.isfile(os.path.join(self.make_order_dir_path(), "done")) or self.order.sources_only

    def handle_successful_build(self):
        with application_builder_critical_lock: # Wait until the order_completed is sent before terminating the worker.
            if not self.order.sources_only:
                self.controller_api.send_order_completed(self.order)
            else:
                self.controller_api.send_sources_only_order_completed(self.order)
        logging.info(f"Build for order #{self.order.id} successful")

    def handle_failed_build(self, exception: Optional[Exception] = None):
        if exception is not None:
            logging.error(f"During build the following exception occurred: {exception}")
        else:
            logging.error(f"The build completed but there is no confirmation of success")
        traceback.print_exc()
        with application_builder_critical_lock: # Wait until the order_failed is sent before terminating the worker.
            if exception is None:
                exception_text = None
            elif isinstance(exception, subprocess.CalledProcessError):
                stdout = self._truncate_tail(exception.stdout, MAX_STDOUT_CHARS)
                stderr = self._truncate_tail(exception.stderr, MAX_STDERR_CHARS)
                exception_text = f"{type(exception)}\n\nstdout: {stdout}\n\nstderr: {stderr}"
            else:
                exception_text = f"{type(exception)} {str(exception)}\n\n{traceback.format_exc()}"
            logging.error(f"exception_text {exception_text}")
            if not self.order.sources_only:
                self.controller_api.send_order_failed(exception_text)
            else:
                self.controller_api.send_sources_only_order_failed(self.order, exception_text)
        logging.error(f"Build for order #{self.order.id} failed")

    @staticmethod
    def _truncate_tail(text: Optional[str], max_chars: int) -> Optional[str]:
        if text is None or len(text) <= max_chars:
            return text
        omitted = len(text) - max_chars
        return f"... (truncated {omitted} chars) ...\n{text[-max_chars:]}"

    def remove_order_dir(self):
        shutil.rmtree(self.make_order_dir_path(), ignore_errors=True)
