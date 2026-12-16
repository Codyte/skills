"""Local HTTP server for report.html with native os.startfile opening (127.0.0.1 only)."""

from __future__ import annotations

import json
import mimetypes
import os
import subprocess
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, List, Optional, Tuple

from .paths import long_path, strip_long_path


def is_path_allowed(target_path: str, allowed_roots: List[str]) -> bool:
    """Verify target_path resolves strictly inside one of allowed_roots."""
    if not target_path:
        return False
    norm_target = os.path.normcase(os.path.realpath(os.path.abspath(strip_long_path(target_path))))
    for root in allowed_roots:
        if not root:
            continue
        norm_root = os.path.normcase(os.path.realpath(os.path.abspath(strip_long_path(root))))
        try:
            if os.path.commonpath([norm_target, norm_root]) == norm_root:
                return True
        except ValueError:
            continue
    return False


def resolve_report_target(target_path: str) -> Tuple[str, str, Optional[str]]:
    """Resolve a report.html file or report directory into (report_dir, entry_file, project_dir)."""
    raw = strip_long_path(os.path.abspath(target_path))
    if os.path.isdir(long_path(raw)):
        report_dir = raw
        entry_file = "report.html"
    else:
        report_dir = os.path.dirname(raw)
        entry_file = os.path.basename(raw) or "report.html"

    entry_abs = os.path.join(report_dir, entry_file)
    if not os.path.isfile(long_path(entry_abs)):
        raise FileNotFoundError(f"Report file not found: {entry_abs}")

    project_dir: Optional[str] = None
    model_json = os.path.join(report_dir, "report_model.json")
    if os.path.isfile(long_path(model_json)):
        try:
            with open(long_path(model_json), "r", encoding="utf-8") as f:
                data = json.load(f)
            meta = data.get("meta") or {}
            pdir = meta.get("projectDir")
            if pdir and os.path.isdir(long_path(pdir)):
                project_dir = strip_long_path(os.path.abspath(pdir))
            else:
                rel_prefix = meta.get("projectRelPrefix")
                if rel_prefix:
                    cand = strip_long_path(os.path.abspath(os.path.join(report_dir, rel_prefix)))
                    if os.path.isdir(long_path(cand)):
                        project_dir = cand
        except Exception:
            project_dir = None

    return report_dir, entry_file, project_dir


def open_native_file(abs_path: str) -> None:
    """Open a local file natively in its default desktop application without browser downloads."""
    clean = strip_long_path(os.path.abspath(abs_path))
    if os.name == "nt":
        os.startfile(clean)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", clean])
    else:
        subprocess.Popen(["xdg-open", clean])


def create_report_server(
    report_dir: str,
    entry_file: str = "report.html",
    project_dir: Optional[str] = None,
    *,
    port: int = 0,
) -> ThreadingHTTPServer:
    """Create a 127.0.0.1-bound ThreadingHTTPServer serving report_dir and /api/open."""
    allowed_roots = [report_dir] + ([project_dir] if project_dir else [])

    class ReportHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/project-file/"):
                if not project_dir:
                    self._send_json(404, {"ok": False, "error": "Project directory not configured"})
                    return
                sub_rel = urllib.parse.unquote(parsed.path[len("/project-file/"):]).lstrip("/")
                if not sub_rel:
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return
                fs_path = os.path.abspath(os.path.join(project_dir, sub_rel))
                if not is_path_allowed(fs_path, [project_dir]):
                    self._send_json(403, {"ok": False, "error": "Forbidden path"})
                    return
                if not os.path.isfile(long_path(fs_path)):
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return

                ext = os.path.splitext(fs_path)[1].lower()
                if ext == ".pdf":
                    ctype = "application/pdf"
                else:
                    ctype, _ = mimetypes.guess_type(fs_path)
                    if not ctype:
                        ctype = "application/octet-stream"
                    if ctype.startswith("text/") or ctype == "application/json":
                        ctype = f"{ctype}; charset=utf-8"

                with open(long_path(fs_path), "rb") as f:
                    data = f.read()

                if ext == ".pdf" and parsed.query:
                    qs = urllib.parse.parse_qs(parsed.query)
                    hl_page_vals = qs.get("highlight_page")
                    bbox_vals = qs.get("bbox")
                    if hl_page_vals and bbox_vals:
                        try:
                            import pymupdf

                            pno = int(hl_page_vals[0]) - 1
                            coords = [float(x) for x in bbox_vals[0].split(",")]
                            if len(coords) == 4 and pno >= 0:
                                doc = pymupdf.open(long_path(fs_path))
                                try:
                                    if pno < len(doc):
                                        page = doc[pno]
                                        rect = pymupdf.Rect(*coords)
                                        if page.rotation != 0:
                                            rect = rect * page.rotation_matrix
                                        r = pymupdf.Rect(
                                            max(page.rect.x0, rect.x0 - 4.0),
                                            max(page.rect.y0, rect.y0 - 4.0),
                                            min(page.rect.x1, rect.x1 + 4.0),
                                            min(page.rect.y1, rect.y1 + 4.0),
                                        )
                                        if not r.is_empty and r.width > 0 and r.height > 0:
                                            page.draw_rect(
                                                r,
                                                color=(0.86, 0.15, 0.15),
                                                fill=(1.0, 0.94, 0.2),
                                                fill_opacity=0.28,
                                                width=2.2,
                                                overlay=True,
                                            )
                                        data = doc.tobytes(deflate=True)
                                finally:
                                    doc.close()
                        except Exception:
                            pass

                base_name = os.path.basename(fs_path)
                ascii_name = base_name.replace('"', "_").encode("latin-1", "replace").decode("latin-1")
                utf8_name = urllib.parse.quote(base_name)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header(
                    "Content-Disposition",
                    f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
                )
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            rel = urllib.parse.unquote(parsed.path).lstrip("/")
            if not rel:
                rel = entry_file
            fs_path = os.path.abspath(os.path.join(report_dir, rel))
            if not is_path_allowed(fs_path, [report_dir]):
                self._send_json(403, {"ok": False, "error": "Forbidden path"})
                return
            if not os.path.isfile(long_path(fs_path)):
                self._send_json(404, {"ok": False, "error": "Not found"})
                return

            ctype, _ = mimetypes.guess_type(fs_path)
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype == "application/json":
                ctype = f"{ctype}; charset=utf-8"

            with open(long_path(fs_path), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/open":
                self._send_json(404, {"ok": False, "error": "Unknown endpoint"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(length, 65536))
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                return

            rel_path = str(body.get("relPath") or "").strip()
            req_path = str(body.get("path") or "").strip()
            if rel_path:
                if not project_dir:
                    self._send_json(403, {"ok": False, "error": "Project directory not configured"})
                    return
                resolved = os.path.abspath(os.path.join(project_dir, rel_path.lstrip("/\\")))
                if not is_path_allowed(resolved, [project_dir]):
                    self._send_json(403, {"ok": False, "error": "Path outside allowed project directory"})
                    return
                req_path = resolved
            elif not req_path or not is_path_allowed(req_path, allowed_roots):
                self._send_json(403, {"ok": False, "error": "Path outside allowed project/report directories"})
                return
            if not os.path.exists(long_path(req_path)):
                self._send_json(404, {"ok": False, "error": f"File not found: {req_path}"})
                return

            try:
                open_native_file(req_path)
                self._send_json(200, {"ok": True, "opened": strip_long_path(os.path.abspath(req_path))})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return ThreadingHTTPServer(("127.0.0.1", port), ReportHandler)


def serve_report(
    target_path: str,
    *,
    port: int = 0,
    open_browser: bool = True,
) -> int:
    """Serve report_dir on 127.0.0.1 and open report.html in default browser until Ctrl+C."""
    report_dir, entry_file, project_dir = resolve_report_target(target_path)
    srv = create_report_server(report_dir, entry_file, project_dir, port=port)
    actual_port = srv.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/{urllib.parse.quote(entry_file)}"

    info = {
        "ok": True,
        "verb": "open",
        "data": {
            "url": url,
            "reportDir": report_dir,
            "projectDir": project_dir,
        },
    }
    sys.stdout.write(json.dumps(info, ensure_ascii=False) + "\n")
    sys.stdout.flush()

    if open_browser:
        webbrowser.open(url)

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
