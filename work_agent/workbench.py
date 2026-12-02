"""Run one Python program with only the supplied assignment files in a fresh WASI guest."""

import errno
from dataclasses import dataclass
from threading import BoundedSemaphore

from .artifact_preview import ARTIFACT_NAME, is_upload_name
from .pdf_documents import MAX_PDF_BYTES
from .storage import MAX_ARTIFACT_BYTES, MAX_FILES


MAX_CODE_BYTES = 32 * 1024
MAX_INPUT_BYTES = 2 * MAX_PDF_BYTES
MAX_LOG_BYTES = 8192
_GUEST_MEMORY_BYTES = 256 * 1024 * 1024
_GUEST_DEADLINE = 15
_GUEST_FUEL = 10_000_000_000
_GUEST_SLOT = BoundedSemaphore(1)


@dataclass(frozen=True)
class WorkbenchResult:
    stdout: str
    stderr: str
    output: bytes | None


class _Files:
    def __init__(self, files: dict[str, bytes]):
        self.files = files.copy()

    def stat(self, path):
        from wasi_python import Stat

        if path == "/":
            return Stat("dir")
        return Stat("file", len(self.read(path)))

    def list(self, path):
        if path != "/":
            self.read(path)
            raise NotADirectoryError(path)
        return [(name, "file") for name in self.files]

    def read(self, path):
        if path == "/":
            raise IsADirectoryError(path)
        try:
            return self.files[path[1:]]
        except KeyError:
            raise FileNotFoundError(path) from None


class _Output(_Files):
    def __init__(self, name: str | None):
        super().__init__({})
        self.name = name

    def write(self, path, data):
        if path[1:] != self.name:
            raise PermissionError(path)
        if len(data) > MAX_ARTIFACT_BYTES:
            raise OSError(errno.EFBIG, "Output exceeds 1 MiB")
        self.files[self.name] = data

    # The output mount accepts only creation or replacement of the one declared file.
    def mkdir(self, path):
        raise PermissionError(path)

    remove = rmdir = mkdir

    def rename(self, src, dst):
        raise PermissionError(dst)


def execute(code: str, inputs: dict[str, bytes], output_name: str | None = None) -> WorkbenchResult:
    if not isinstance(code, str) or not code.strip() or "\0" in code or len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise ValueError("Supply a nonempty Python program of at most 32 KiB without NUL characters.")
    if output_name is not None and (not isinstance(output_name, str) or not ARTIFACT_NAME.fullmatch(output_name)):
        raise ValueError("Choose a simple .md, .csv or .xlsx output filename.")
    if not isinstance(inputs, dict) or len(inputs) > MAX_FILES:
        raise ValueError(f"Select at most {MAX_FILES} input files.")
    for name, data in inputs.items():
        if not isinstance(name, str) or not is_upload_name(name) or ":" in name or len(name.encode("utf-8")) > 255:
            raise ValueError("Each input must have a flat filename supported by the workbench.")
        if not isinstance(data, bytes):
            raise ValueError("Each selected input must contain file bytes.")
    if sum(map(len, inputs.values())) > MAX_INPUT_BYTES:
        raise ValueError("Selected workbench inputs exceed 32 MiB.")

    try:
        from wasi_python import Mount, run
        from wasmtime import WasmtimeError
    except (ImportError, OSError, RuntimeError) as exc:
        raise ValueError("The Python workbench runtime is unavailable.") from exc
    output = _Output(output_name)
    mounts = [Mount(_Files(inputs), "/inputs"), Mount(output, "/outputs", writable=True)]
    try:
        with _GUEST_SLOT:
            done = run(
                ["-c", code], root=False, mounts=mounts, fuel=_GUEST_FUEL,
                deadline_s=_GUEST_DEADLINE, memory_bytes=_GUEST_MEMORY_BYTES,
                output_bytes=MAX_LOG_BYTES, max_file_calls=4096, max_open_files=64,
            )
    except (ImportError, OSError, RuntimeError, WasmtimeError) as exc:
        raise ValueError("The Python workbench could not start its guest runtime.") from exc
    if done.trapped:
        raise ValueError(f"Python execution stopped ({done.trapped}).")
    if done.truncated:
        raise ValueError(f"Python exceeded the {MAX_LOG_BYTES}-byte log limit on {', '.join(done.truncated)}.")
    if done.files and done.files.faults:
        raise ValueError("The workbench could not serve a selected file.")
    if done.files and done.files.refused_total:
        refused = done.files.refused[0]
        if refused.errno.name == "EFBIG":
            raise ValueError("Generated output exceeds 1 MiB.")
        raise ValueError("Python attempted a file operation outside the declared output.")
    stdout = done.stdout.decode("utf-8", errors="replace")
    stderr = done.stderr.decode("utf-8", errors="replace")
    if done.exit_code != 0:
        detail = (stderr or stdout).strip()[-1600:]
        raise ValueError(f"Python exited with status {done.exit_code}. {detail}".strip())
    if output_name is not None and output_name not in output.files:
        raise ValueError(f"Python did not create /outputs/{output_name}.")
    return WorkbenchResult(stdout, stderr, output.files.get(output_name))
