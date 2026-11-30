import asyncio
import logging
import posixpath
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit, urlunsplit

import httpx
from clients.base import TorrentClient
from pathlib import Path
from urllib.parse import unquote


logger = logging.getLogger(__name__)


def _sanitize_base_url(url: str | None) -> str:
    raw_url = str(url or "").strip()
    if not raw_url:
        return "<missing>"

    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return "<invalid-url>"

    hostname = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    if parsed.username or parsed.password:
        netloc = f"<redacted>@{hostname}{port}" if hostname else "<redacted>"
    else:
        netloc = parsed.netloc or hostname

    sanitized = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    return sanitized or raw_url

class RTorrentClient(TorrentClient):
    display_name = "rTorrent"

    def __init__(self, config):
        super().__init__(config)
        # rTorrent typically runs behind Nginx/Apache at /RPC2
        self.url = config.get("TORRENT_CLIENT_URL", "http://localhost/RPC2")
        self.username = config.get("TORRENT_CLIENT_USERNAME", "")
        self.password = config.get("TORRENT_CLIENT_PASSWORD", "")
        self.digest_auth = config.get("RTORRENT_DIGEST_AUTH", False)

        # scgi+unix:///path/to/socket talks to rTorrent's native SCGI
        # listener (network.scgi.open_local) directly over a unix socket
        self.socket_path = None
        if self.url.startswith("scgi+unix://"):
            self.socket_path = unquote(self.url[len("scgi+unix://"):])
            if not self.socket_path:
                raise ValueError("scgi+unix:// TORRENT_CLIENT_URL is missing a socket path")
        
        # Standard ruTorrent label field is usually d.custom1
        self.label_attr = "d.custom1" 
        self.comment_attr = "d.custom2"

    async def _request(self, method: str, params: list = None):
        """
        Internal helper to construct XML-RPC requests manually 
        to ensure async compatibility with httpx.
        """
        if params is None:
            params = []

        sanitized_url = _sanitize_base_url(self.url)

        # Build XML payload manually to avoid blocking xmlrpc libraries
        xml_params = ""
        for p in params:
            if isinstance(p, int):
                # i8 is safer for file sizes
                xml_params += f"<param><value><i8>{p}</i8></value></param>"
            elif isinstance(p, str):
                # Basic XML escaping
                safe_str = p.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                xml_params += f"<param><value><string>{safe_str}</string></value></param>"
            elif isinstance(p, float):
                xml_params += f"<param><value><double>{p}</double></value></param>"
        
        payload = f"""<?xml version='1.0'?>
<methodCall>
<methodName>{method}</methodName>
<params>{xml_params}</params>
</methodCall>"""

        if self.socket_path:
            return await self._scgi_request(method, payload, sanitized_url)

        headers = {"Content-Type": "text/xml"}
        if self.digest_auth:
            auth = httpx.DigestAuth(self.username, self.password) if self.username else None
        else:
            auth = (self.username, self.password) if self.username else None

        try:
            # verify=False handles self-signed certs often found on seedboxes
            async with httpx.AsyncClient(timeout=10.0, verify=False) as client:
                resp = await client.post(self.url, content=payload, headers=headers, auth=auth)
                resp.raise_for_status()
                return self._parse_xml_response(resp.text)
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code if e.response is not None else "unknown"
            logger.error(
                "rTorrent XML-RPC HTTP error: url=%s method=%s status=%s digest_auth=%s error=%s",
                sanitized_url,
                method,
                status_code,
                bool(self.digest_auth),
                str(e),
            )
            raise Exception(f"rTorrent connection failed: {e}")
        except httpx.RequestError as e:
            logger.error(
                "rTorrent XML-RPC request error: url=%s method=%s status=%s digest_auth=%s error=%s",
                sanitized_url,
                method,
                "n/a",
                bool(self.digest_auth),
                str(e),
            )
            raise Exception(f"rTorrent connection failed: {e}")
        except Exception as e:
            logger.error(
                "rTorrent XML-RPC unexpected error: url=%s method=%s status=%s digest_auth=%s error=%s",
                sanitized_url,
                method,
                "n/a",
                bool(self.digest_auth),
                str(e),
            )
            raise Exception(f"rTorrent connection failed: {e}")

    async def _scgi_request(self, method: str, payload: str, sanitized_url: str):
        """Speaks native SCGI to rTorrent's unix-socket listener."""
        body = payload.encode("utf-8")
        scgi_headers = b"CONTENT_LENGTH\x00" + str(len(body)).encode("ascii") + b"\x00SCGI\x001\x00"
        request = str(len(scgi_headers)).encode("ascii") + b":" + scgi_headers + b"," + body

        writer = None
        try:
            async def _exchange():
                nonlocal writer
                reader, writer = await asyncio.open_unix_connection(self.socket_path)
                writer.write(request)
                await writer.drain()
                # rTorrent closes the SCGI connection after answering
                return await reader.read()

            data = await asyncio.wait_for(_exchange(), timeout=10.0)
            text = data.decode("utf-8", errors="replace")
            # Tolerate responders that prepend Status:/HTTP-style headers
            xml_start = text.find("<?xml")
            if xml_start > 0:
                text = text[xml_start:]
            return self._parse_xml_response(text)
        except Exception as e:
            logger.error(
                "rTorrent XML-RPC request error: url=%s method=%s status=%s digest_auth=%s error=%s",
                sanitized_url,
                method,
                "n/a",
                bool(self.digest_auth),
                str(e),
            )
            raise Exception(f"rTorrent connection failed: {e}")
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

    def _parse_xml_response(self, xml_str):
        """Parses the XML-RPC response."""
        try:
            # .strip() is crucial for some webservers that add newlines before <?xml>
            root = ET.fromstring(xml_str.strip())
            
            # Check for Faults
            fault = root.find(".//fault")
            if fault:
                err = fault.find(".//string")
                raise Exception(f"XML-RPC Fault: {err.text if err is not None else 'Unknown'}")
            
            # Recursive parser for params
            def parse_node(node):
                if node.find("string") is not None:
                    return node.find("string").text or ""
                if node.find("i8") is not None:
                    return int(node.find("i8").text)
                if node.find("i4") is not None:
                    return int(node.find("i4").text)
                if node.find("int") is not None:
                    return int(node.find("int").text)
                if node.find("double") is not None:
                    return float(node.find("double").text)
                if node.find("array") is not None:
                    data_node = node.find("array/data")
                    return [parse_node(v) for v in data_node.findall("value")]
                if node.find("struct") is not None:
                    data = {}
                    for member in node.findall("struct/member"):
                        key = member.find("name").text
                        val = parse_node(member.find("value"))
                        data[key] = val
                    return data
                return None

            # Success response is usually inside params -> param -> value
            param = root.find(".//params/param/value")
            if param is not None:
                return parse_node(param)
            return None
        except Exception as e:
            # Include snippet of raw response in error for debugging
            raise Exception(f"Failed to parse rTorrent response: {e} | Raw: {xml_str[:100]}...")

    # --- ABSTRACT METHODS IMPLEMENTATION ---

    async def get_api_version(self):
        """Required by abstract base class."""
        try:
            return await self._request("system.client_version")
        except:
            return "Unknown"

    async def get_files(self, torrent_hash):
        """
        Required by abstract base class.
        Returns list of files: [{'name': '...', 'size': 123}, ...]
        """
        try:
            # f.multicall: target, glob, cmd1, cmd2...
            # f.path gives relative path, f.size_bytes gives size
            files_data = await self._request("f.multicall", [torrent_hash, "", "f.path=", "f.size_bytes="])
            
            result = []
            for f in files_data:
                # f is a list [path, size]
                if len(f) >= 2:
                    result.append({
                        "name": f[0],
                        "size": f[1]
                    })
            return result
        except Exception:
            return []

    # --- STANDARD METHODS ---

    async def login(self):
        # Ping command
        try:
            await self._request("system.client_version")
            return True
        except Exception as exc:
            logger.warning(
                "rTorrent login check failed: url=%s username_present=%s password_present=%s digest_auth=%s error=%s",
                _sanitize_base_url(self.url),
                bool(self.username),
                bool(self.password),
                bool(self.digest_auth),
                str(exc),
            )
            return False

    async def get_status(self):
        try:
            version = await self._request("system.client_version")
            return {
                "status": "success",
                "message": f"{self.display_name} is connected.",
                "version": f"rTorrent {version}",
                "display_name": self.display_name
            }
        except Exception as e:
            return {
                "status": "error", 
                "message": str(e),
                "display_name": self.display_name # <--- ADDED
            }

    async def get_categories(self):
        try:
            # Fetch all unique labels currently in use
            # d.multicall2 signature: target, view, cmd...
            labels = await self._request("d.multicall2", ["", "main", self.label_attr + "="])
            unique = set(r[0] for r in labels if r and r[0])
            return {l: {"name": l} for l in unique}
        except:
            return {}

    async def add_torrent(self, torrent_url: str, category: str = "", **kwargs):
        try:
            # load.start_verbose downloads the URL and starts it
            cmds = ["", torrent_url]
            
            # 1. Set Category (Label)
            if category:
                cmds.append(f'{self.label_attr}.set="{category}"')
            
            # 2. Set Comment (MID) if provided
            # This mimics what ruTorrent does. We store the MID in d.custom2
            # so we can retrieve it later via get_torrents_with_metadata.
            if kwargs.get("mid"):
                mid_val = kwargs["mid"]
                # Format strictly as MID=12345 so the app regex matches it
                comment = f"MID={mid_val}"
                
                # Optional: If you want ruTorrent to parse URLS, add VRS24mrker prefix, 
                # but plain text is safer for your app's regex.
                cmds.append(f'{self.comment_attr}.set="{comment}"')

            await self._request("load.start_verbose", cmds)
            return {"status": "success", "message": "Torrent added to rTorrent"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def get_torrent_info(self, torrent_hash: str):
        try:
            # Fetch specific fields
            # d.state (1=open/0=closed), d.is_active (1=started/0=stopped), d.complete (1=done)
            name = await self._request("d.name", [torrent_hash])
            directory = await self._request("d.directory", [torrent_hash])
            is_multi_file = await self._request("d.is_multi_file", [torrent_hash])
            down_rate = await self._request("d.down.rate", [torrent_hash])
            done = await self._request("d.completed_bytes", [torrent_hash])
            size = await self._request("d.size_bytes", [torrent_hash])
            label = await self._request(self.label_attr, [torrent_hash])
            comment = await self._request(self.comment_attr, [torrent_hash])
            
            is_open = await self._request("d.state", [torrent_hash]) 
            is_active = await self._request("d.is_active", [torrent_hash]) 
            is_hash_checking = await self._request("d.is_hash_checking", [torrent_hash])
            is_complete = await self._request("d.complete", [torrent_hash])

            return self._format_data(
                torrent_hash, name, directory, is_multi_file, down_rate, done, size, label, comment,
                is_open, is_active, is_hash_checking, is_complete
            )
        except:
            return None

    async def get_torrent_info_batch(self, hashes: list):
        if not hashes: return {"torrents": {}}
        try:
            data = await self._request(
                "d.multicall2",
                ["", "main"] + self._get_torrent_info_multicall_cmds()
            )

            result = {}
            target_hashes = {
                self._normalize_hash(raw_hash) for raw_hash in hashes if self._normalize_hash(raw_hash)
            }

            for row in data:
                hash_val, info = self._parse_torrent_info_multicall_row(row)
                if hash_val and info and hash_val in target_hashes:
                    result[hash_val] = info

            return {"torrents": self.normalize_torrent_info_map(result)}
        except:
            return {"torrents": {}}

    async def get_tracker_messages(self, hashes: list[str]) -> dict[str, str] | None:
        """What MAM's tracker last said for these torrents, from rTorrent's d.message ("Tracker: [...]")."""
        wanted = {self._normalize_hash(h) for h in hashes or [] if self._normalize_hash(h)}
        if not wanted:
            return {}
        try:
            rows = await self._request("d.multicall2", ["", "main", "d.hash=", "d.message="])
        except Exception:
            return None
        messages = {}
        for row in rows or []:
            hash_val = self._normalize_hash(row[0] if len(row) > 0 else "")
            message = self._tracker_message(row[1] if len(row) > 1 else "")
            if hash_val in wanted and message:
                messages[hash_val] = message
        result = {}
        for hash_val, message in messages.items():
            try:
                trackers = await self._request("t.multicall", [hash_val.upper(), "", "t.url="])
            except Exception:
                continue
            urls = [str(t[0] if isinstance(t, list) and t else t or "").lower() for t in trackers or []]
            if any("myanonamouse" in url for url in urls):
                result[hash_val] = message
        return result

    @staticmethod
    def _tracker_message(raw) -> str:
        """The tracker's own words from a d.message, or "" when it isn't about the tracker.

        rTorrent writes e.g. 'Tracker: [v6 : Could not connect to server  |  v4 : Failure reason
        "Unregistered torrent"]'; older versions leave out the v4/v6 parts.
        """
        text = str(raw or "").strip()
        if not text.startswith("Tracker:"):
            return ""
        text = text[len("Tracker:"):].strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        parts = []
        for part in text.split("|"):
            part = re.sub(r"^\s*v[46]\s*:\s*", "", part).strip()
            reason = re.match(r'^Failure reason\s*"(.*)"$', part)
            if reason:
                part = reason.group(1).strip()
            if part and part not in parts:
                parts.append(part)
        # The tracker refusing the torrent matters more than one address family not connecting.
        refusals = [p for p in parts if "could not connect" not in p.lower()]
        return "; ".join(refusals or parts)

    # Paths per rm/rmdir command, so a torrent with many files stays under the argument limit.
    _DELETE_CHUNK = 100

    async def remove_torrent(self, hash_val: str, delete_files: bool = False) -> dict:
        hash_upper = str(hash_val).upper()
        if delete_files:
            # rTorrent's d.erase never deletes data, so rTorrent runs rm on its own machine, on
            # its own paths. Only the files the torrent lists are deleted, then the folders they
            # leave empty: never a whole folder.
            try:
                plan = await self._deletion_plan(hash_upper)
            except Exception as exc:
                if "info-hash not found" in str(exc):
                    return {"error": "rTorrent doesn't have this torrent anymore."}
                return {"error": f"rTorrent couldn't say where its files are ({self._fault_text(exc)})."}
            if isinstance(plan, str):
                return {"error": plan}
            files, folders = plan
            try:
                await self._request("execute.throw", ["", "true"])
            except Exception as exc:
                return {"error": "rTorrent isn't allowed to run commands, so it can't delete the files. "
                                 f"Nothing was removed. ({self._fault_text(exc)})"}
            try:
                await self._request("d.stop", [hash_upper])
                await self._request("d.close", [hash_upper])
                for start in range(0, len(files), self._DELETE_CHUNK):
                    await self._request("execute.throw", ["", "rm", "-f", "--", *files[start:start + self._DELETE_CHUNK]])
            except Exception as exc:
                return {"error": "rTorrent couldn't delete all the files (it may not have permission). "
                                 f"The torrent is stopped but still in rTorrent. ({self._fault_text(exc)})"}
            for start in range(0, len(folders), self._DELETE_CHUNK):
                try:
                    # rmdir only removes empty folders; one that still holds something stays.
                    await self._request("execute.nothrow", ["", "rmdir", "--", *folders[start:start + self._DELETE_CHUNK]])
                except Exception:
                    pass
        try:
            await self._request("d.erase", [hash_upper])
            return {"ok": True}
        except Exception as exc:
            if "info-hash not found" in str(exc):
                return {"error": "rTorrent doesn't have this torrent anymore."}
            return {"error": f"rTorrent couldn't remove it ({self._fault_text(exc)})."}

    @staticmethod
    def _fault_text(exc) -> str:
        """rTorrent's own words from an XML-RPC fault, without the wrapping and raw XML."""
        text = str(exc)
        if "XML-RPC Fault: " in text:
            text = text.split("XML-RPC Fault: ", 1)[1].split(" | Raw:", 1)[0]
        return text.strip().rstrip(".") or "no details"

    async def _deletion_plan(self, hash_upper: str):
        """The torrent's files and then its folders, deepest first, as rTorrent sees them.

        Returns ``(files, folders)``, or a message saying why they can't be deleted safely.
        """
        directory = str(await self._request("d.directory", [hash_upper]) or "").strip()
        is_multi_file = self._is_truthy(await self._request("d.is_multi_file", [hash_upper]))
        rows = await self._request("f.multicall", [hash_upper, "", "f.path="]) or []
        try:
            default_dir = str(await self._request("directory.default") or "").strip()
        except Exception:
            default_dir = ""
        if not directory.startswith("/"):
            return "rTorrent didn't give a full path for its files, so they weren't deleted."
        directory = posixpath.normpath(directory)
        if directory == "/":
            return "rTorrent says the files are in /, so they weren't deleted."
        files = []
        folders = set()
        for row in rows:
            relative = str((row[0] if isinstance(row, list) and row else row) or "")
            parts = relative.split("/")
            if not relative or relative.startswith("/") or any(part in ("", ".", "..") for part in parts):
                return f"rTorrent listed an odd file path ({relative!r}), so nothing was deleted."
            files.append(posixpath.join(directory, relative))
            if is_multi_file:
                for depth in range(1, len(parts)):
                    folders.add(posixpath.join(directory, *parts[:depth]))
        if not files:
            return "rTorrent didn't list any files for it, so nothing was deleted."
        if is_multi_file:
            # A multi-file torrent's directory is its own folder; still never the download folder itself.
            folders.add(directory)
        keep = {"/"}
        if default_dir.startswith("/"):
            keep.add(posixpath.normpath(default_dir))
        ordered = sorted((f for f in folders if f not in keep), key=lambda f: (-f.count("/"), f))
        return files, ordered

    async def get_torrents_with_metadata(self):
        """
        Returns list of all torrents with metadata.
        Decodes URL-encoded comments common in ruTorrent (e.g., MID%3D123 -> MID=123).
        """
        try:
            data = await self._request(
                "d.multicall2",
                ["", "main", "d.hash=", "d.name=", "d.directory=", "d.is_multi_file=", self.label_attr + "=", self.comment_attr + "="]
            )
            
            results = []
            for r in data:
                raw_hash = self._normalize_hash(r[0] if len(r) > 0 else "")
                raw_name = r[1] if len(r) > 1 else ""
                raw_directory = r[2] if len(r) > 2 else ""
                raw_is_multi_file = r[3] if len(r) > 3 else 0
                raw_category = r[4] if len(r) > 4 else ""
                raw_comment = r[5] if len(r) > 5 else ""
                
                # FIX: Unquote the comment to handle URL-encoded characters
                # 'MID%3D123' becomes 'MID=123'
                clean_comment = unquote(raw_comment)
                
                results.append(self.normalize_torrent_info({
                    "hash": raw_hash,
                    "name": raw_name,
                    "save_path": self._build_save_path(raw_directory, raw_name, raw_is_multi_file),
                    "category": raw_category,
                    "comment": clean_comment,
                }, hash_val=raw_hash))
            
            return results
        except Exception:
            return []

    def _normalize_hash(self, value) -> str:
        return str(value or "").strip().lower()

    def _get_torrent_info_multicall_cmds(self):
        return [
            "d.hash=",
            "d.name=",
            "d.directory=",
            "d.is_multi_file=",
            "d.down.rate=",
            "d.completed_bytes=",
            "d.size_bytes=",
            self.label_attr + "=",
            self.comment_attr + "=",
            "d.state=",
            "d.is_active=",
            "d.is_hash_checking=",
            "d.complete=",
        ]

    def _parse_torrent_info_multicall_row(self, row):
        hash_val = self._normalize_hash(row[0] if len(row) > 0 else "")
        if not hash_val:
            return "", None

        info = self._format_data(
            hash_val,
            row[1] if len(row) > 1 else "",
            row[2] if len(row) > 2 else "",
            row[3] if len(row) > 3 else 0,
            row[4] if len(row) > 4 else 0,
            row[5] if len(row) > 5 else 0,
            row[6] if len(row) > 6 else 0,
            row[7] if len(row) > 7 else "",
            row[8] if len(row) > 8 else "",
            row[9] if len(row) > 9 else 0,
            row[10] if len(row) > 10 else 0,
            row[11] if len(row) > 11 else 0,
            row[12] if len(row) > 12 else 0,
        )
        return hash_val, info

    def _is_truthy(self, value) -> bool:
        try:
            return int(value) != 0
        except (TypeError, ValueError):
            return bool(value)

    def _build_save_path(self, directory, name, is_multi_file) -> str:
        directory_str = str(directory or "").strip()
        if not directory_str:
            return ""
        if self._is_truthy(is_multi_file):
            return str(Path(directory_str).parent)
        return directory_str

    def _map_state(self, is_open, is_active, is_hashing, is_complete) -> str:
        complete = self._is_truthy(is_complete)
        if self._is_truthy(is_hashing):
            return "checkingUP" if complete else "checkingDL"
        if not self._is_truthy(is_open) or not self._is_truthy(is_active):
            return "pausedUP" if complete else "pausedDL"
        return "uploading" if complete else "downloading"

    def _format_data(self, hash_val, name, directory, is_multi_file, down_rate, done, size, label, comment, is_open, is_active, is_hashing, is_complete):
        state = self._map_state(is_open, is_active, is_hashing, is_complete)

        progress = (done / size) if size > 0 else 0
        eta = -1
        if state == "downloading" and down_rate > 0:
            eta = int((size - done) / down_rate)

        return self.normalize_torrent_info({
            "name": name,
            "hash": self._normalize_hash(hash_val),
            "progress": progress,
            "eta": eta,
            "state": state,
            "category": label,
            "save_path": self._build_save_path(directory, name, is_multi_file),
            "comment": unquote(str(comment or "").strip()),
            "total_size": size,
            "tracker_error": "",
        }, hash_val=self._normalize_hash(hash_val))
