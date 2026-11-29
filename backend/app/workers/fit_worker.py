"""Private subprocess entry point for a single model fit."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from threading import Thread
from time import sleep

logger = logging.getLogger(__name__)


def _watch_windows_pipe() -> None:
    from ctypes import WinDLL
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPDWORD, LPVOID
    from msvcrt import get_osfhandle

    peek = WinDLL("kernel32").PeekNamedPipe
    peek.argtypes = (HANDLE, LPVOID, DWORD, LPDWORD, LPDWORD, LPDWORD)
    peek.restype = BOOL
    handle = get_osfhandle(sys.stdin.fileno())
    while peek(handle, None, 0, None, None, None):
        sleep(0.2)


def _watch_parent() -> None:
    # The supervisor is the only writer. If it dies, the pipe closes even when
    # Celery or the OS killed it before Python could run a finally block.
    try:
        if os.name == "nt":
            _watch_windows_pipe()
        else:
            os.read(sys.stdin.fileno(), 1)
    finally:
        os._exit(2)


def main() -> None:
    Thread(target=_watch_parent, daemon=True, name="atlas-fit-parent-watch").start()

    import joblib
    import pyarrow
    from threadpoolctl import threadpool_limits

    from app.core.exceptions import DatasetValidationError, TrainingError
    from app.ml.algorithms import get_algorithm
    from app.ml.training import TrainingConfig, train_algorithm
    from app.ml.validation import read_dataframe

    directory = Path(sys.argv[1])
    request = json.loads((directory / "input.json").read_text(encoding="utf-8"))
    try:
        fit_threads = request.get("fit_threads", 1)
        pyarrow.set_cpu_count(1)
        pyarrow.set_io_thread_count(1)
        frame = read_dataframe(Path(request["dataset_path"]), request["original_filename"])
        config = TrainingConfig(**request["config"])
        spec = get_algorithm(request["algorithm"], config.problem_type)
        # Keep joblib pools inside the fit process so stopping the process also
        # stops native libraries and parallel model fitting.
        with (
            joblib.parallel_config(backend="threading", n_jobs=fit_threads),
            threadpool_limits(limits=1),
        ):
            result = train_algorithm(
                frame, spec, request["hyperparameters"], config, fit_threads=fit_threads
            )
            joblib.dump(result, directory / "result.joblib")
    except Exception as exc:
        retryable = isinstance(exc, (ConnectionError, TimeoutError)) or isinstance(
            exc.__cause__, (ConnectionError, TimeoutError)
        )
        message = str(exc) if isinstance(exc, (DatasetValidationError, TrainingError)) else ""
        if not message:
            logger.exception("Model fit subprocess failed")
            message = "Model fitting failed in the subprocess."
        (directory / "error.json").write_text(
            json.dumps({"message": message[:4000], "retryable": retryable}),
            encoding="utf-8",
        )


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        logger.exception("Fit subprocess could not return an outcome")
        os._exit(1)
    # Files are closed by main. Exit without joining the control-pipe watcher.
    os._exit(0)
