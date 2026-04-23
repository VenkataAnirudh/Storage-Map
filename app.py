import os
import time
import shutil
import psutil
import json
import subprocess
import platform
import heapq
import threading
from pathlib import Path
from collections import defaultdict
from datetime import datetime
from queue import Queue, Empty
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, jsonify, request, send_from_directory, Response
from flask_cors import CORS

app = Flask(__name__, static_folder=".", static_url_path="")
CORS(app)

_cache = {"data": None, "ts": 0}
CACHE_TTL = 60
_recent_scans = []
MAX_RECENT = 10

CATEGORIES = {
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico", ".bmp", ".tiff"},
    "Videos": {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv", ".m4v"},
    "Audio": {".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".wma"},
    "Documents": {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".rtf", ".odt"},
    "Archives": {".zip", ".tar", ".gz", ".7z", ".rar", ".bz2", ".xz"},
    "Code": {".py", ".js", ".ts", ".html", ".css", ".cpp", ".c", ".java", ".json", ".xml", ".yaml", ".yml", ".sh", ".sql"},
    "Executables": {".exe", ".dll", ".so", ".app", ".dmg", ".msi"},
}

def categorize(ext):
    ext = ext.lower()
    for cat, exts in CATEGORIES.items():
        if ext in exts:
            return cat
    return "Other"

def human_size(b):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} PB"

def get_dir_size_fast(dirpath):
    total = 0
    try:
        with os.scandir(dirpath) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        total += get_dir_size_fast(entry.path)
                except (PermissionError, OSError):
                    continue
    except (PermissionError, OSError):
        pass
    return total

def scan_dir_multithreaded(root, result_queue):
    executor = ThreadPoolExecutor(max_workers=16)
    active_tasks = 0
    lock = threading.Lock()
    cond = threading.Condition(lock)

    def worker(path):
        nonlocal active_tasks
        try:
            dirs_to_submit = []
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            dirs_to_submit.append(entry.path)
                            result_queue.put({"type": "dir"})
                        elif entry.is_file(follow_symlinks=False):
                            stat = entry.stat(follow_symlinks=False)
                            result_queue.put({
                                "type": "file",
                                "path": entry.path,
                                "dirpath": path,
                                "name": entry.name,
                                "size": stat.st_size,
                                "mtime": stat.st_mtime
                            })
                    except (PermissionError, OSError):
                        pass
            
            with lock:
                for d in dirs_to_submit:
                    active_tasks += 1
                    executor.submit(worker, d)
        except (PermissionError, OSError):
            pass
        finally:
            with lock:
                active_tasks -= 1
                if active_tasks == 0:
                    cond.notify_all()

    with lock:
        active_tasks += 1
        executor.submit(worker, root)
        
    with cond:
        while active_tasks > 0:
            cond.wait()
            
    result_queue.put({"type": "done"})
    executor.shutdown(wait=False)

def build_payload(status, start_time, total_size, total_files, total_dirs, categories, extensions, top_files, category_top_files, dir_sizes, usage, root):
    ext_list = [{"ext": k, "size": v["size"], "size_h": human_size(v["size"]), "count": v["count"]} for k, v in extensions.items()]
    ext_list.sort(key=lambda x: x["size"], reverse=True)

    sorted_top_files = [f for _, _, f in sorted(top_files, key=lambda x: x[0], reverse=True)]
    
    cat_files_capped = {}
    for c, h in category_top_files.items():
        cat_files_capped[c] = [f for _, _, f in sorted(h, key=lambda x: x[0], reverse=True)]

    top_dirs_list = sorted(
        [{"path": k, "size": v, "size_h": human_size(v)} for k, v in dir_sizes.items()],
        key=lambda x: x["size"],
        reverse=True
    )[:30]

    return {
        "status": status,
        "root": root,
        "total_size": total_size,
        "total_size_h": human_size(total_size),
        "total_files": total_files,
        "total_dirs": total_dirs,
        "scan_time": round(time.time() - start_time, 2),
        "disk": {
            "total": usage.total, "total_h": human_size(usage.total),
            "used": usage.used, "used_h": human_size(usage.used),
            "free": usage.free, "free_h": human_size(usage.free),
            "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0
        },
        "categories": [
            {
                "name": k, "size": v["size"], "size_h": human_size(v["size"]), "count": v["count"],
                "percent": round(v["size"] / total_size * 100, 1) if total_size else 0
            } for k, v in categories.items()
        ],
        "extensions": ext_list[:30],
        "top_files": sorted_top_files,
        "category_files": cat_files_capped,
        "top_dirs": top_dirs_list
    }

@app.route("/")
def index():
    return send_from_directory(".", "index.html")

@app.route("/api/disks")
def get_disks():
    disks = []
    for part in psutil.disk_partitions(all=False):
        if os.name == 'nt' and ('cdrom' in part.opts or not part.fstype):
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append({
                "device": part.device,
                "mountpoint": part.mountpoint,
                "fstype": part.fstype,
                "total": usage.total,
                "total_h": human_size(usage.total),
                "used": usage.used,
                "used_h": human_size(usage.used),
                "free": usage.free,
                "free_h": human_size(usage.free),
                "percent": round(usage.percent, 1)
            })
        except (PermissionError, OSError):
            continue
    return jsonify(disks)

@app.route("/api/scan")
def api_scan():
    root = request.args.get("path", "~")
    if root.startswith("~"):
        root = os.path.expanduser("~")
        
    if os.name == 'nt' and len(root) == 2 and root.endswith(':'):
        root += '\\'
        
    root = os.path.abspath(root)

    if not os.path.exists(root):
        return Response(f"data: {json.dumps({'status': 'error', 'error': f'Path not found: {root}'})}\n\n", mimetype="text/event-stream")
    if not os.path.isdir(root):
        return Response(f"data: {json.dumps({'status': 'error', 'error': f'Not a directory: {root}'})}\n\n", mimetype="text/event-stream")

    def generate():
        q = Queue()
        threading.Thread(target=scan_dir_multithreaded, args=(root, q), daemon=True).start()

        categories = defaultdict(lambda: {"size": 0, "count": 0})
        extensions = defaultdict(lambda: {"size": 0, "count": 0})
        top_files = []
        category_top_files = defaultdict(list)
        dir_sizes = defaultdict(int)
        
        total_size = 0
        total_files = 0
        total_dirs = 0
        start_time = time.time()
        last_yield = time.time()

        usage = shutil.disk_usage(root)

        while True:
            try:
                item = q.get(timeout=0.05)
                if item["type"] == "done":
                    break
                elif item["type"] == "dir":
                    total_dirs += 1
                elif item["type"] == "file":
                    total_files += 1
                    size = item["size"]
                    total_size += size
                    
                    fname = item["name"]
                    ext = Path(fname).suffix.lower()
                    cat = categorize(ext)
                    ext_key = ext if ext else "(no extension)"

                    categories[cat]["size"] += size
                    categories[cat]["count"] += 1
                    extensions[ext_key]["size"] += size
                    extensions[ext_key]["count"] += 1

                    rel = os.path.relpath(item["dirpath"], root)
                    top_part = rel.split(os.sep)[0]
                    if top_part != '.':
                        dir_sizes[os.path.join(root, top_part)] += size

                    file_info = {
                        "path": item["path"],
                        "name": fname,
                        "size": size,
                        "size_h": human_size(size),
                        "category": cat,
                        "extension": ext_key,
                        "modified": datetime.fromtimestamp(item["mtime"]).isoformat()
                    }
                    
                    if len(top_files) < 200:
                        heapq.heappush(top_files, (size, item["path"], file_info))
                    elif size > top_files[0][0]:
                        heapq.heapreplace(top_files, (size, item["path"], file_info))
                        
                    cat_list = category_top_files[cat]
                    if len(cat_list) < 200:
                        heapq.heappush(cat_list, (size, item["path"], file_info))
                    elif size > cat_list[0][0]:
                        heapq.heapreplace(cat_list, (size, item["path"], file_info))
                        
            except Empty:
                pass

            now = time.time()
            if now - last_yield >= 0.5:
                last_yield = now
                payload = build_payload("progress", start_time, total_size, total_files, total_dirs, categories, extensions, top_files, category_top_files, dir_sizes, usage, root)
                yield f"data: {json.dumps(payload)}\n\n"

        payload = build_payload("complete", start_time, total_size, total_files, total_dirs, categories, extensions, top_files, category_top_files, dir_sizes, usage, root)
        
        _recent_scans.insert(0, {
            "path": root, "timestamp": datetime.now().isoformat(), "size": total_size, "files": total_files
        })
        if len(_recent_scans) > MAX_RECENT: _recent_scans.pop()
        
        yield f"data: {json.dumps(payload)}\n\n"

    return Response(generate(), mimetype="text/event-stream")

@app.route("/api/file_details")
def api_file_details():
    path = request.args.get("path")
    if not path or not os.path.exists(path):
        return jsonify({"error": "File not found"}), 404

    try:
        stat_info = os.stat(path)
        is_dir = os.path.isdir(path)

        if is_dir:
            size = get_dir_size_fast(path) 
        else:
            size = stat_info.st_size

        details = {
            "path": path,
            "name": os.path.basename(path),
            "is_directory": is_dir,
            "size": size,
            "size_h": human_size(size),
            "created": datetime.fromtimestamp(stat_info.st_ctime).strftime("%Y-%m-%d %H:%M:%S"),
            "modified": datetime.fromtimestamp(stat_info.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "accessed": datetime.fromtimestamp(stat_info.st_atime).strftime("%Y-%m-%d %H:%M:%S"),
        }

        if not is_dir:
            ext = Path(path).suffix.lower()
            details["extension"] = ext if ext else "none"
            details["category"] = categorize(ext)

        return jsonify(details)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/open")
def api_open():
    path = request.args.get("path")
    if not path:
        return jsonify({"error": "No path provided"}), 400
    if not os.path.exists(path):
        return jsonify({"error": f"Path does not exist: {path}"}), 404

    try:
        system = platform.system()
        if system == "Windows":
            if os.path.isdir(path):
                subprocess.Popen(["explorer", path])
            else:
                os.startfile(path)
        elif system == "Darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])

        return jsonify({"success": True, "message": f"Opened: {os.path.basename(path)}"})
    except Exception as e:
        return jsonify({"error": f"Failed to open: {str(e)}"}), 500

@app.route("/api/open_location")
def api_open_location():
    path = request.args.get("path")
    if not path:
        return jsonify({"error": "No path provided"}), 400
    if not os.path.exists(path):
        return jsonify({"error": f"Path does not exist: {path}"}), 404

    try:
        system = platform.system()
        if system == "Windows":
            subprocess.Popen(["explorer", "/select,", path])
        elif system == "Darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            dir_path = os.path.dirname(path) if not os.path.isdir(path) else path
            subprocess.Popen(["xdg-open", dir_path])

        return jsonify({"success": True, "message": f"Opened location for: {os.path.basename(path)}"})
    except Exception as e:
        return jsonify({"error": f"Failed to open location: {str(e)}"}), 500

@app.route("/api/delete", methods=["POST"])
def api_delete():
    path = request.json.get("path")
    if not path or not os.path.exists(path):
        return jsonify({"error": "Path not found"}), 404

    try:
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
        return jsonify({"success": True, "message": f"Successfully deleted: {os.path.basename(path)}"})
    except PermissionError:
        return jsonify({"error": "Permission denied. The file may be in use or require administrator privileges."}), 403
    except Exception as e:
        return jsonify({"error": f"Delete failed: {str(e)}"}), 500

@app.route("/api/browse")
def api_browse():
    path = request.args.get("path", "~")
    if path.startswith("~"):
        path = os.path.expanduser("~")
        
    if os.name == 'nt' and len(path) == 2 and path.endswith(':'):
        path += '\\'
        
    path = os.path.abspath(path)

    if not os.path.exists(path):
        return jsonify({"error": "Directory not found"}), 404
    if not os.path.isdir(path):
        return jsonify({"error": "Not a directory"}), 400

    items = []
    try:
        for entry in os.scandir(path):
            try:
                is_symlink = entry.is_symlink()
                stat_info = entry.stat(follow_symlinks=False)
                is_dir = entry.is_dir(follow_symlinks=False)

                if is_dir:
                    raw_size = get_dir_size_fast(entry.path)
                else:
                    raw_size = stat_info.st_size

                items.append({
                    "name": entry.name,
                    "path": entry.path,
                    "is_dir": is_dir,
                    "is_symlink": is_symlink,
                    "size": raw_size,
                    "size_h": human_size(raw_size),
                    "modified": datetime.fromtimestamp(stat_info.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "hidden": entry.name.startswith(".")
                })
            except (PermissionError, OSError):
                pass

        items.sort(key=lambda x: (not x["is_dir"], -x["size"]))

    except PermissionError:
        return jsonify({"error": "Permission denied"}), 403
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    return jsonify({"path": path, "items": items})

@app.route("/api/recent")
def api_recent():
    return jsonify(_recent_scans[:10])

@app.route("/api/export")
def api_export():
    data = request.args.get("data")
    if data:
        return jsonify({"data": data})
    return jsonify({"error": "No data to export"}), 400

if __name__ == "__main__":
    print("\n" + "=" * 55)
    print("  StorageMap — Know Your Space")
    print("=" * 55)
    print("  📊  Open in browser: http://127.0.0.1:5000")
    print("  💡  Press Ctrl+C to stop")
    print("=" * 55 + "\n")
    app.run(debug=True, port=5000, threaded=True)