"""Fixed parser entrypoint. No downloaded code, shell, OCR, external commands/URLs."""
import json
import math
import os
from pathlib import Path
import sys


def windows_limits(memory):
    import win32api
    import win32job
    job = win32job.CreateJobObject(None, None)
    code = win32job.JobObjectExtendedLimitInformation
    policy = win32job.QueryInformationJobObject(job, code)
    limits = policy["BasicLimitInformation"]
    limits["LimitFlags"] = (win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY |
                            win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS)
    limits["ActiveProcessLimit"] = 1
    policy["ProcessMemoryLimit"] = int(memory)
    win32job.SetInformationJobObject(job, code, policy)
    win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
    return job


def main():
    os.umask(0o077)
    directory = Path(sys.argv[1])
    kind = sys.argv[2]
    limits = json.loads((directory / "limits.json").read_text())
    memory = limits["worker_memory_bytes"]
    if os.name == "nt":
        # Parent also enforces the wall-clock deadline and output cap.
        _job = windows_limits(memory)
    else:
        import resource
        if sys.platform.startswith("linux"):
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        # macOS RSS is supervised by the parent; RLIMIT_AS is unreliable there.
        cpu = max(1, math.ceil(limits["worker_seconds"]))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        file_cap = max(limits["max_image_bytes"], limits["max_text_chars"] * 6 + 8192)
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_cap, file_cap))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    result = {}
    try:
        source = directory / "input.bin"
        if source.stat().st_size > limits["max_download_bytes"]:
            raise ValueError("input cap")
        if kind == "pdf":
            from pypdf import PdfReader
            reader = PdfReader(source, strict=True)
            if reader.is_encrypted:
                raise ValueError("encrypted PDF")
            # Page-tree traversal/decompression may itself be costly: the entire
            # reader and len() stay inside CPU/RSS/time constrained subprocess.
            count = len(reader.pages)
            pieces, remaining, any_text, visited = [], limits["max_text_chars"], False, 0
            clipped = count > limits["max_pages"]
            for index in range(min(count, limits["max_pages"])):
                heading = f"--- Page {index + 1} ---\n"
                if remaining <= len(heading):
                    clipped = True
                    break
                text = (reader.pages[index].extract_text() or "").strip()
                any_text |= bool(text)
                piece = heading + text
                pieces.append(piece[:remaining])
                remaining -= len(pieces[-1])
                visited += 1
                if len(piece) > len(pieces[-1]) or remaining <= 2:
                    clipped = True
                    break
                pieces.append("\n\n")
                remaining -= 2
            body = "".join(pieces)
            if not any_text:
                body = "No text layer found in inspected pages; OCR was not run."
            prefix = f"PDF: inspected {visited} of {count} pages. "
            if clipped:
                prefix += "TRUNCATED by page/text limits. "
            result = {"kind": kind, "text": (prefix + "\n" + body)[:limits["max_text_chars"]]}
        elif kind == "image":
            import warnings
            from PIL import Image
            Image.MAX_IMAGE_PIXELS = limits["max_image_pixels"]
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.format not in {"JPEG", "PNG", "GIF", "WEBP"}:
                    raise ValueError("unsupported image")
                if image.width * image.height > limits["max_image_pixels"]:
                    raise ValueError("image pixel cap")
                image.verify()
            with Image.open(source) as image:
                image.seek(0)
                image.load()
                image.thumbnail((limits["max_image_edge"],) * 2)
                clean = image.convert("RGB")
                # New pixels only: no EXIF, ICC, comments, attachments or animation.
                output = Image.new("RGB", clean.size)
                output.paste(clean)
                output.save(directory / "image.bin", format="JPEG", quality=85)
            result = {"kind": kind, "format": "jpeg"}
        elif kind == "text":
            raw = source.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            cap = limits["max_text_chars"]
            if len(text) > cap:
                notice = "\n[TRUNCATED by text limit]"
                text = text[:max(0, cap-len(notice))] + notice[:cap]
            result = {"kind": kind, "text": text}
        else:
            raise ValueError("unsupported kind")
    except Exception:
        result = {"error": "Attachment parser rejected input or reached a resource limit."}
    (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    main()
