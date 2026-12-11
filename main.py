#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VOID HOST ADVANCED
Single-file Telegram Python project hosting manager.
Run: python main.py
"""
import os
import sys
import asyncio
from pathlib import Path

# ========================= VOID HOST CONFIG =========================
BOT_TOKEN = "9173078483:AAG9cpkBevQudGxKzfI4qZCH1K56X7KvWcg"
OWNER_CHAT_ID = 9049534388
MAX_UPLOAD_MB = 100

DEFAULT_HOST_ROOT = os.getenv("RENDER_DISK_PATH", "").strip() or str(Path(__file__).resolve().parent / "void_host_data")
HOST_ROOT = os.getenv("HOST_ROOT", DEFAULT_HOST_ROOT)

if not BOT_TOKEN:
    raise ValueError("CONFIG ERROR: BOT_TOKEN missing")
if OWNER_CHAT_ID <= 0:
    raise ValueError("CONFIG ERROR: OWNER_CHAT_ID invalid")
if not 1 <= MAX_UPLOAD_MB <= 2000:
    raise ValueError("CONFIG ERROR: MAX_UPLOAD_MB out of range")

import os, sys, json, time, uuid, shutil, zipfile, signal, threading, subprocess, tarfile
from pathlib import Path, PurePosixPath
from datetime import datetime
from collections import deque
import psutil

ROOT = Path(HOST_ROOT)
PROJECTS_DIR = ROOT / "projects"
LOGS_DIR = ROOT / "logs"
DB_FILE = ROOT / "projects.json"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

LOCK = threading.RLock()
PROJECTS = {}
RUNTIMES = {}
WAITING_INPUT = set()
FILE_VIEWS = {}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def save_db():
    with LOCK:
        DB_FILE.write_text(json.dumps(PROJECTS, ensure_ascii=False, indent=2), encoding="utf-8")

def load_db():
    global PROJECTS
    if DB_FILE.exists():
        try:
            PROJECTS = json.loads(DB_FILE.read_text(encoding="utf-8"))
        except Exception:
            PROJECTS = {}
    else:
        PROJECTS = {}
    for pid, p in PROJECTS.items():
        Path(p["path"]).mkdir(parents=True, exist_ok=True)
        p.setdefault("created_at", now())
        p.setdefault("main_file", "main.py")
        p.setdefault("status", "STOPPED")
        p.setdefault("restart_count", 0)
    save_db()

load_db()

def project_dir(pid):
    if pid not in PROJECTS:
        raise KeyError("Project not found")
    base = Path(PROJECTS[pid]["path"]).resolve()
    if base.parent != PROJECTS_DIR.resolve():
        raise ValueError("Invalid project path")
    return base

def log_path(pid):
    return LOGS_DIR / f"{pid}.log"

def write_log(pid, text):
    with open(log_path(pid), "a", encoding="utf-8", errors="replace") as f:
        f.write(text)

def safe_relative(name):
    name = str(name).replace("\\", "/")
    p = PurePosixPath(name)
    if p.is_absolute() or any(part in ("..", "") for part in p.parts):
        raise ValueError("Unsafe file path")
    return p

def extract_zip_safely(zip_path, destination):
    destination = Path(destination).resolve()
    total = 0
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > 5000:
            raise ValueError("ZIP has too many files (max 5000)")
        for info in infos:
            rel = safe_relative(info.filename)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError("ZIP symlink rejected")
            total += info.file_size
            if total > 500 * 1024 * 1024:
                raise ValueError("Extracted ZIP exceeds 500 MB")
            target = (destination / Path(*rel.parts)).resolve()
            if destination not in target.parents and target != destination:
                raise ValueError("ZIP path traversal blocked")
        zf.extractall(destination)

def detect_main(folder):
    preferred = ["main.py", "bot.py", "app.py", "run.py", "index.py"]
    pyfiles = list(folder.rglob("*.py"))
    for name in preferred:
        for p in pyfiles:
            if p.name.lower() == name:
                return str(p.relative_to(folder))
    return str(pyfiles[0].relative_to(folder)) if pyfiles else "main.py"

def new_project_from_file(filename, data):
    pid = str(int(time.time() * 1000) % 9000 + 1000)
    while pid in PROJECTS:
        pid = str(int(pid) + 1)
    folder = PROJECTS_DIR / pid
    folder.mkdir(parents=True, exist_ok=False)
    lower = filename.lower()
    tmp = ROOT / f"upload_{uuid.uuid4().hex}"
    tmp.write_bytes(data)
    try:
        if lower.endswith(".zip"):
            extract_zip_safely(tmp, folder)
            children = list(folder.iterdir())
            if len(children) == 1 and children[0].is_dir():
                wrapper = children[0]
                for item in list(wrapper.iterdir()):
                    shutil.move(str(item), str(folder / item.name))
                wrapper.rmdir()
        elif lower.endswith(".py"):
            shutil.copy2(tmp, folder / Path(filename).name)
        else:
            raise ValueError("Only ZIP or .py files accepted")
    finally:
        tmp.unlink(missing_ok=True)
    main_file = detect_main(folder)
    PROJECTS[pid] = {
        "id": pid, "name": Path(filename).stem[:50], "path": str(folder),
        "main_file": main_file, "status": "STOPPED", "created_at": now(),
        "restart_count": 0, "last_exit": None
    }
    log_path(pid).write_text(f"[{now()}] Project created from {filename}\n", encoding="utf-8")
    save_db()
    return pid

def _reader_loop(pid, master_fd, proc):
    import select
    while True:
        try:
            ready, _, _ = select.select([master_fd], [], [], 1.0)
            if ready:
                chunk = os.read(master_fd, 4096)
                if not chunk:
                    break
                write_log(pid, chunk.decode("utf-8", errors="replace"))
            if proc.poll() is not None and not ready:
                break
        except (OSError, ValueError):
            break
    try:
        os.close(master_fd)
    except OSError:
        pass
    with LOCK:
        RUNTIMES.pop(pid, None)
        if pid in PROJECTS:
            PROJECTS[pid]["status"] = "STOPPED"
            PROJECTS[pid]["last_exit"] = proc.poll()
            save_db()
    write_log(pid, f"\n[{now()}] Process ended (exit={proc.poll()})\n")

def start_project(pid):
    import pty, termios
    with LOCK:
        if pid not in PROJECTS:
            raise KeyError("Project not found")
        current = RUNTIMES.get(pid)
        if current and current["process"].poll() is None:
            return False, "Already running"
        folder = project_dir(pid)
        main = (folder / PROJECTS[pid]["main_file"]).resolve()
        if folder.resolve() not in main.parents or not main.is_file():
            raise FileNotFoundError("Main Python file not found")
        master_fd, slave_fd = pty.openpty()
        env = os.environ.copy()
        env.update({"PYTHONUNBUFFERED": "1", "VOID_PROJECT_ID": pid})
        proc = subprocess.Popen(
            [sys.executable, "-u", str(main)], cwd=str(folder), env=env,
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            start_new_session=True, close_fds=True
        )
        os.close(slave_fd)
        thread = threading.Thread(target=_reader_loop, args=(pid, master_fd, proc), daemon=True)
        RUNTIMES[pid] = {"process": proc, "master_fd": master_fd, "reader": thread, "started_at": time.time()}
        PROJECTS[pid]["status"] = "RUNNING"
        PROJECTS[pid]["restart_count"] = int(PROJECTS[pid].get("restart_count", 0))
        save_db()
        thread.start()
        write_log(pid, f"\n[{now()}] Started: {PROJECTS[pid]['main_file']} (PID {proc.pid})\n")
        return True, f"Started (PID {proc.pid})"

def stop_project(pid, force=False):
    with LOCK:
        rt = RUNTIMES.get(pid)
        if not rt or rt["process"].poll() is not None:
            if pid in PROJECTS:
                PROJECTS[pid]["status"] = "STOPPED"
                save_db()
            return False, "Project is not running"
        proc = rt["process"]
        try:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
    return True, "Force stopped" if force else "Stop signal sent"

def restart_project(pid):
    stop_project(pid, force=False)
    time.sleep(1)
    PROJECTS[pid]["restart_count"] = int(PROJECTS[pid].get("restart_count", 0)) + 1
    save_db()
    return start_project(pid)

def send_terminal_input(pid, text):
    with LOCK:
        rt = RUNTIMES.get(pid)
        if not rt or rt["process"].poll() is not None:
            return False
        os.write(rt["master_fd"], (text + "\n").encode("utf-8", errors="replace"))
        return True

def project_metrics(pid):
    p = PROJECTS[pid]
    rt = RUNTIMES.get(pid)
    cpu = ram = 0.0
    process_id = None
    if rt and rt["process"].poll() is None:
        process_id = rt["process"].pid
        try:
            proc = psutil.Process(process_id)
            cpu = proc.cpu_percent(interval=0.15)
            ram = proc.memory_info().rss / (1024 * 1024)
        except (psutil.Error, OSError):
            pass
    folder = project_dir(pid)
    disk = 0
    for f in folder.rglob("*"):
        try:
            if f.is_file(): disk += f.stat().st_size
        except OSError: pass
    uptime = int(time.time() - rt["started_at"]) if rt and rt["process"].poll() is None else 0
    return {"cpu": cpu, "ram": ram, "disk": disk / (1024 * 1024), "pid": process_id, "uptime": uptime}

def tail_log(pid, lines=40):
    p = log_path(pid)
    if not p.exists(): return "No logs yet."
    return "".join(p.read_text(encoding="utf-8", errors="replace").splitlines(True)[-lines:])[-3500:] or "No logs yet."

def list_files(pid, rel=""):
    folder = project_dir(pid)
    base = (folder / rel).resolve()
    if folder.resolve() not in base.parents and base != folder.resolve():
        raise ValueError("Invalid path")
    if not base.is_dir(): raise NotADirectoryError(rel)
    items = sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    return [(x.name, x.is_dir(), str(x.relative_to(folder))) for x in items[:40]]

def safe_file(pid, rel):
    folder = project_dir(pid)
    p = (folder / safe_relative(rel)).resolve()
    if folder.resolve() not in p.parents or not p.is_file():
        raise FileNotFoundError("File not found")
    return p

print(f"✅ STEP 3 COMPLETED — manager ready; data directory: {ROOT}")

from telegram import Update, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

HOME_ROWS = [
    ["➕ New Project", "📁 All Projects"],
    ["🖥 Server Status", "💾 Storage"],
    ["⚙️ Settings", "ℹ️ Help"],
]
HOME_KB = ReplyKeyboardMarkup(HOME_ROWS, resize_keyboard=True, is_persistent=True)

def kb(rows):
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)

def project_running(pid):
    rt = RUNTIMES.get(str(pid))
    return bool(rt and rt["process"].poll() is None)

def project_menu(pid):
    return kb([
        ["▶️ Start", "⏹ Stop", "🔄 Restart"],
        ["🛑 Force Stop", "⌨️ Terminal", "📜 Logs"],
        ["📂 Files", "📊 Resources", "📦 Requirements"],
        ["⚙️ Main File", "🗜 Export ZIP", "🗑 Delete"],
        ["📁 All Projects", "🏠 Main Menu"],
    ])

def terminal_menu():
    return kb([
        ["↵ Send Enter", "⛔ Ctrl+C"],
        ["📜 Refresh Logs", "📊 Resources"],
        ["⬅️ Project Menu", "🏠 Main Menu"],
    ])

def files_menu(pid, rel=""):
    rows = []
    if rel:
        rows.append(["⬆️ Parent Folder"])
    rows.extend([
        ["📄 Create Text File", "📁 Create Folder"],
        ["📤 Upload File", "🗜 Download Project ZIP"],
        ["🔄 Refresh Files"],
        ["⬅️ Project Menu", "🏠 Main Menu"],
    ])
    return kb(rows)

def owner_only(update):
    return bool(update.effective_chat and update.effective_chat.id == OWNER_CHAT_ID)

async def deny(update):
    if update.effective_message:
        await update.effective_message.reply_text(
            "⛔ This bot is restricted to the authorized owner.",
            reply_markup=ReplyKeyboardRemove()
        )

async def send_home(update_or_query, context=None):
    message = update_or_query.effective_message if isinstance(update_or_query, Update) else update_or_query
    await message.reply_text(
        "🖥 VOID HOST — CONTROL CENTER\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Python Hosting Server ready.\n\n"
        "➕ New Project — upload ZIP/.py\n"
        "📁 All Projects — project list\n"
        "🖥 Server Status — server resources\n"
        "💾 Storage — disk usage\n\n"
        "Choose an option from the fixed keyboard below.",
        reply_markup=HOME_KB
    )

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    context.user_data.clear()
    await send_home(update, context)

async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    context.user_data.clear()
    await send_home(update, context)

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    await update.effective_message.reply_text(
        "ℹ️ VOID HOST HELP\n\n"
        "• Send ZIP/.py document to create a new project\n"
        "• Select a project from All Projects\n"
        "• Use Project Menu for Start/Stop/Logs/Terminal/Files\n"
        "• While in Terminal mode, plain text goes to selected project\n"
        "• Leave Terminal via Project Menu or Main Menu\n"
        "• In File Manager, select a file to Open/Download/Edit",
        reply_markup=HOME_KB
    )

async def projects_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    await show_projects(update.effective_message, 0, context)

async def show_projects(message, page=0, context=None):
    ids = sorted(PROJECTS.keys(), key=lambda x: int(x))
    if not ids:
        await message.reply_text(
            "📁 ALL PROJECTS\n\nNo projects yet. Send a ZIP or .py document.",
            reply_markup=HOME_KB
        )
        return
    size = 12
    page = max(0, min(int(page), (len(ids)-1)//size))
    if context is not None:
        context.user_data["project_page"] = page
    subset = ids[page*size:(page+1)*size]
    rows = []
    for pid in subset:
        p = PROJECTS[pid]
        icon = "🟢" if project_running(pid) else "⚪"
        rows.append([f"{icon} #{pid} | {p.get('name','Project')[:28]}"])
    nav = []
    if page > 0: nav.append("⬅️ Previous Projects")
    if (page+1)*size < len(ids): nav.append("Next Projects ➡️")
    if nav: rows.append(nav)
    rows.append(["🏠 Main Menu"])
    await message.reply_text(
        f"📁 ALL PROJECTS\n━━━━━━━━━━━━━━━━━━\n"
        f"Total: {len(ids)} | Page: {page+1}/{(len(ids)-1)//size+1}\n"
        "Select a project:",
        reply_markup=kb(rows)
    )

async def show_project_panel(message, pid):
    pid = str(pid)
    if pid not in PROJECTS:
        return await message.reply_text("❌ Project not found.", reply_markup=HOME_KB)
    p = PROJECTS[pid]
    running = project_running(pid)
    m = project_metrics(pid)
    status = "🟢 RUNNING" if running else "⚪ STOPPED"
    await message.reply_text(
        f"📦 PROJECT CONTROL — #{pid}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Name: {p.get('name','Project')}\n"
        f"Status: {status}\n"
        f"Main File: {p.get('main_file','main.py')}\n"
        f"PID: {m['pid'] or '-'}\n"
        f"CPU: {m['cpu']:.1f}%\n"
        f"RAM: {m['ram']:.1f} MB\n"
        f"Storage: {m['disk']:.2f} MB\n"
        f"Uptime: {m['uptime']} sec\n"
        f"Restart Count: {p.get('restart_count',0)}\n\n"
        "Choose an action from the fixed keyboard below.",
        reply_markup=project_menu(pid)
    )

async def show_logs(message, pid):
    pid = str(pid)
    if pid not in PROJECTS:
        return await message.reply_text("❌ Project not found.", reply_markup=HOME_KB)
    text = tail_log(pid, 70)
    await message.reply_text(
        f"📜 SELECTED PROJECT LOGS — #{pid}\n"
        f"━━━━━━━━━━━━━━━━━━\n{text[-3300:]}",
        reply_markup=kb([
            ["🔄 Refresh Logs", "📥 Download Logs"],
            ["⬅️ Project Menu", "🏠 Main Menu"]
        ])
    )

async def show_files(message, pid, rel="", context=None):
    pid = str(pid)
    if pid not in PROJECTS:
        return await message.reply_text("❌ Project not found.", reply_markup=HOME_KB)
    try:
        items = list_files(pid, rel)
    except Exception as e:
        return await message.reply_text(f"❌ File listing error: {e}", reply_markup=project_menu(pid))
    rows = []
    if context is not None:
        context.user_data["file_browser_pid"] = pid
        context.user_data["file_browser_path"] = rel
    file_map = {}
    for name, isdir, path in items:
        label = ("📁 " if isdir else "📄 ") + name[:48]
        file_map[label] = {"path": path, "isdir": isdir}
        rows.append([label])
    if context is not None:
        context.user_data["file_button_map"] = file_map
    await message.reply_text(
        f"📂 FILE MANAGER — PROJECT #{pid}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Path: /{rel}\n"
        f"Entries shown: {len(items)}\n"
        "Select a folder or file:",
        reply_markup=files_menu(pid, rel) if not rows else kb(rows + files_menu(pid, rel).keyboard)
    )

async def show_file_actions(message, pid, path, context=None):
    p = safe_file(pid, path)
    size = p.stat().st_size
    if context is not None:
        context.user_data["selected_file"] = {"pid": str(pid), "path": path}
    if size <= 128 * 1024:
        try:
            preview = p.read_text(encoding="utf-8", errors="replace")
            preview = preview[:2500] or "(Empty file)"
        except Exception:
            preview = "Binary file — preview unavailable. Download to view."
    else:
        preview = "File is large; Telegram preview limited. Download to view."
    await message.reply_text(
        f"📄 FILE DETAILS\n━━━━━━━━━━━━━━━━━━\n"
        f"Project: #{pid}\nPath: {path}\nSize: {size:,} bytes\n\n"
        f"PREVIEW:\n{preview}",
        reply_markup=kb([
            ["⬇️ Download Selected File", "✏️ Edit Selected File"],
            ["✏️ Rename Selected", "🗑 Delete Selected File"],
            ["⬅️ Back to Files"],
            ["⬅️ Project Menu", "🏠 Main Menu"]
        ])
    )

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    doc = update.message.document
    if doc.file_size and doc.file_size > MAX_UPLOAD_MB * 1024 * 1024:
        return await update.message.reply_text(
            f"❌ File too large. Max {MAX_UPLOAD_MB} MB allowed.",
            reply_markup=HOME_KB
        )
    filename = Path(doc.file_name or "upload.bin").name
    status = await update.message.reply_text("⏳ Uploading file...")
    try:
        tgfile = await context.bot.get_file(doc.file_id)
        data = bytes(await tgfile.download_as_bytearray())
        target_pid = context.user_data.pop("upload_to_project_pid", None)
        if target_pid:
            if target_pid not in PROJECTS:
                raise ValueError("Target project not found")
            rel = safe_relative(filename)
            dest = (project_dir(target_pid) / Path(*rel.parts)).resolve()
            if project_dir(target_pid).resolve() not in dest.parents:
                raise ValueError("Unsafe destination")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            write_log(target_pid, f"\n[{now()}] File uploaded: {filename}\n")
            await status.edit_text(f"✅ File uploaded to Project #{target_pid}: {filename}")
            await show_files(update.effective_message, target_pid, context.user_data.get("file_browser_path", ""), context)
            return
        if not (filename.lower().endswith(".zip") or filename.lower().endswith(".py")):
            raise ValueError("Only .zip or .py files for a new project.")
        pid = new_project_from_file(filename, data)
        context.user_data["selected_project"] = pid
        await status.edit_text(
            f"✅ PROJECT CREATED\nID: #{pid}\nMain file: {PROJECTS[pid]['main_file']}\n"
            "Use Project Menu to Start."
        )
        await show_project_panel(update.effective_message, pid)
    except Exception as e:
        await status.edit_text(f"❌ Upload failed: {str(e)[:800]}")

async def install_requirements(pid, chat_id, context):
    folder = project_dir(pid)
    req = folder / "requirements.txt"
    if not req.is_file():
        await context.bot.send_message(chat_id, f"Project #{pid}: requirements.txt not found.")
        return
    await context.bot.send_message(chat_id, f"⏳ Project #{pid}: installing requirements...")
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-r", str(req)],
        cwd=str(folder), capture_output=True, text=True, timeout=900
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    write_log(pid, "\n[requirements install]\n" + output + "\n")
    msg = "✅ Requirements installed" if proc.returncode == 0 else f"❌ Installation failed (code {proc.returncode})"
    await context.bot.send_message(chat_id, f"{msg}\nLast output:\n{output[-2500:]}")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    text = (update.message.text or "").strip()
    pid = context.user_data.get("selected_project")
    if text in ("🏠 Main Menu", "/start", "/menu"):
        context.user_data.clear()
        return await send_home(update, context)
    if text == "ℹ️ Help":
        return await help_cmd(update, context)
    if text == "📁 All Projects":
        context.user_data.pop("terminal_input_pid", None)
        return await show_projects(update.effective_message, context.user_data.get("project_page", 0), context)
    if text == "🖥 Server Status":
        return await status_cmd(update, context)
    if text == "💾 Storage":
        du = shutil.disk_usage(ROOT)
        return await update.message.reply_text(
            f"💾 HOST STORAGE\nUsed: {du.used/1024**3:.2f} GB\n"
            f"Free: {du.free/1024**3:.2f} GB\nTotal: {du.total/1024**3:.2f} GB",
            reply_markup=HOME_KB
        )
    if text == "⚙️ Settings":
        return await update.message.reply_text(
            "⚙️ SETTINGS\nUpload limit: " + str(MAX_UPLOAD_MB) + " MB\n"
            "Project data: " + str(PROJECTS_DIR),
            reply_markup=kb([["📊 Server Status"], ["🏠 Main Menu"]])
        )
    if text == "➕ New Project":
        context.user_data.pop("terminal_input_pid", None)
        return await update.message.reply_text(
            "➕ NEW PROJECT\nSend a ZIP or .py file as a Telegram Document.",
            reply_markup=kb([["📁 All Projects"], ["🏠 Main Menu"]])
        )

    if text == "⬅️ Previous Projects":
        page = max(0, int(context.user_data.get("project_page", 0)) - 1)
        context.user_data["project_page"] = page
        return await show_projects(update.effective_message, page, context)
    if text == "Next Projects ➡️":
        page = int(context.user_data.get("project_page", 0)) + 1
        context.user_data["project_page"] = page
        return await show_projects(update.effective_message, page, context)
    if text.startswith(("🟢 #", "⚪ #")):
        try:
            selected = text.split("#", 1)[1].split("|", 1)[0].strip()
            if selected not in PROJECTS: raise ValueError("Project not found")
            context.user_data["selected_project"] = selected
            context.user_data.pop("terminal_input_pid", None)
            return await show_project_panel(update.effective_message, selected)
        except Exception as e:
            return await update.message.reply_text(f"❌ Project selection failed: {e}", reply_markup=HOME_KB)

    state = context.user_data.pop("file_action", None)
    if state:
        action, target_pid, rel = state
        try:
            if action == "create_path":
                safe_relative(text)
                context.user_data["file_action"] = ("create_content", target_pid, text)
                return await update.message.reply_text("Now send the file content.")
            if action == "create_folder":
                dest = (project_dir(target_pid) / safe_relative(text)).resolve()
                if project_dir(target_pid).resolve() not in dest.parents:
                    raise ValueError("Unsafe path")
                dest.mkdir(parents=True, exist_ok=False)
                return await update.message.reply_text(f"✅ Folder created: {text}", reply_markup=files_menu(target_pid, context.user_data.get("file_browser_path", "")))
            if action == "rename_file":
                old_path = safe_file(target_pid, rel)
                new_rel = safe_relative(text)
                new_path = (project_dir(target_pid) / Path(*new_rel.parts)).resolve()
                if project_dir(target_pid).resolve() not in new_path.parents:
                    raise ValueError("Unsafe destination")
                new_path.parent.mkdir(parents=True, exist_ok=True)
                old_path.rename(new_path)
                return await update.message.reply_text(f"✅ Renamed to: {text}", reply_markup=files_menu(target_pid, context.user_data.get("file_browser_path", "")))
            if action == "create_content":
                dest = (project_dir(target_pid) / safe_relative(rel)).resolve()
                if project_dir(target_pid).resolve() not in dest.parents:
                    raise ValueError("Unsafe path")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
                return await update.message.reply_text(f"✅ File created: {rel}", reply_markup=files_menu(target_pid, context.user_data.get("file_browser_path", "")))
            if action == "edit":
                dest = safe_file(target_pid, rel)
                if dest.stat().st_size > 1024 * 1024:
                    raise ValueError("Cannot edit files over 1 MB")
                dest.write_text(text, encoding="utf-8")
                return await update.message.reply_text(f"✅ File updated: {rel}", reply_markup=files_menu(target_pid, context.user_data.get("file_browser_path", "")))
            if action == "main":
                safe_file(target_pid, text)
                PROJECTS[target_pid]["main_file"] = text
                save_db()
                return await update.message.reply_text(f"✅ Main file set: {text}", reply_markup=project_menu(target_pid))
        except Exception as e:
            return await update.message.reply_text(f"❌ File operation failed: {e}", reply_markup=project_menu(target_pid))

    terminal_pid = context.user_data.get("terminal_input_pid")
    terminal_controls = {"⬅️ Project Menu", "📜 Refresh Logs", "📊 Resources", "↵ Send Enter", "⛔ Ctrl+C"}
    if terminal_pid and text not in terminal_controls:
        if not project_running(terminal_pid):
            context.user_data.pop("terminal_input_pid", None)
            return await update.message.reply_text("❌ Project is not running. Terminal mode closed.", reply_markup=project_menu(terminal_pid))
        if not send_terminal_input(terminal_pid, text):
            return await update.message.reply_text("❌ Terminal input failed.")
        return await update.message.reply_text(f"⌨️ Input sent → Project #{terminal_pid}", reply_markup=terminal_menu())

    pid = str(context.user_data.get("selected_project") or "")
    if pid and pid in PROJECTS:
        if text == "▶️ Start":
            ok, msg = start_project(pid)
            await update.message.reply_text(("✅ " if ok else "ℹ️ ") + msg, reply_markup=project_menu(pid))
            return await show_project_panel(update.effective_message, pid)
        if text == "⏹ Stop":
            ok, msg = stop_project(pid, force=False)
            await update.message.reply_text(("✅ " if ok else "ℹ️ ") + msg, reply_markup=project_menu(pid))
            return await show_project_panel(update.effective_message, pid)
        if text == "🛑 Force Stop":
            ok, msg = stop_project(pid, force=True)
            await update.message.reply_text(("✅ " if ok else "ℹ️ ") + msg, reply_markup=project_menu(pid))
            return await show_project_panel(update.effective_message, pid)
        if text == "🔄 Restart":
            ok, msg = restart_project(pid)
            await update.message.reply_text(("✅ " if ok else "ℹ️ ") + msg, reply_markup=project_menu(pid))
            return await show_project_panel(update.effective_message, pid)
        if text == "↵ Send Enter":
            if not send_terminal_input(pid, ""):
                return await update.message.reply_text("❌ Enter failed.", reply_markup=terminal_menu())
            return await update.message.reply_text("↵ Enter sent.", reply_markup=terminal_menu())
        if text == "⛔ Ctrl+C":
            rt = RUNTIMES.get(pid)
            if rt and rt["process"].poll() is None:
                try: os.write(rt["master_fd"], b"\x03")
                except OSError: pass
            return await update.message.reply_text("⛔ Ctrl+C sent.", reply_markup=terminal_menu())
        if text == "⌨️ Terminal":
            if not project_running(pid):
                return await update.message.reply_text("❌ Project not running. Start it first.", reply_markup=project_menu(pid))
            context.user_data["terminal_input_pid"] = pid
            return await update.message.reply_text(
                f"⌨️ INTERACTIVE TERMINAL — #{pid}\n"
                "Text messages now go to the selected project's stdin.\n"
                "Leave Terminal via Project Menu.",
                reply_markup=terminal_menu()
            )
        if text in ("📜 Logs", "🔄 Refresh Logs", "📜 Refresh Logs"):
            return await show_logs(update.effective_message, pid)
        if text == "📥 Download Logs":
            p = log_path(pid)
            with p.open("rb") as f:
                await update.message.reply_document(f, filename=f"project_{pid}.log")
            return
        if text == "📂 Files":
            return await show_files(update.effective_message, pid, "", context)
        if text == "📊 Resources":
            m = project_metrics(pid)
            return await update.message.reply_text(
                f"📊 PROJECT RESOURCES — #{pid}\nCPU: {m['cpu']:.1f}%\n"
                f"RAM: {m['ram']:.1f} MB\nStorage: {m['disk']:.2f} MB\n"
                f"PID: {m['pid'] or '-'}\nUptime: {m['uptime']} sec",
                reply_markup=project_menu(pid)
            )
        if text == "📦 Requirements":
            context.application.create_task(install_requirements(pid, OWNER_CHAT_ID, context))
            return await update.message.reply_text("⏳ Requirements installation queued.", reply_markup=project_menu(pid))
        if text == "⚙️ Main File":
            context.user_data["file_action"] = ("main", pid, "")
            return await update.message.reply_text(
                f"Current Main File: {PROJECTS[pid]['main_file']}\nSend new relative path (e.g. app.py).",
                reply_markup=ReplyKeyboardRemove()
            )
        if text == "🗜 Export ZIP" or text == "🗜 Download Project ZIP":
            out = ROOT / f"project_{pid}.zip"
            folder = project_dir(pid)
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for f in folder.rglob("*"):
                    if f.is_file(): z.write(f, f.relative_to(folder))
            with out.open("rb") as f:
                await update.message.reply_document(f, filename=out.name)
            out.unlink(missing_ok=True)
            return await update.message.reply_text("✅ Project ZIP sent.", reply_markup=project_menu(pid))
        if text == "🗑 Delete":
            context.user_data["confirm_delete_pid"] = pid
            return await update.message.reply_text(
                f"⚠️ Permanently delete Project #{pid}?",
                reply_markup=kb([["✅ Confirm Delete", "❌ Cancel Delete"], ["🏠 Main Menu"]])
            )
        if text == "⬅️ Project Menu":
            context.user_data.pop("terminal_input_pid", None)
            return await show_project_panel(update.effective_message, pid)
        if text == "⬅️ All Projects":
            return await show_projects(update.effective_message, 0, context)

    if text == "❌ Cancel Delete":
        context.user_data.pop("confirm_delete_pid", None)
        if pid and pid in PROJECTS: return await show_project_panel(update.effective_message, pid)
        return await send_home(update, context)
    if text == "✅ Confirm Delete":
        target = context.user_data.pop("confirm_delete_pid", None)
        if target and target in PROJECTS:
            stop_project(target, force=True)
            shutil.rmtree(project_dir(target), ignore_errors=True)
            log_path(target).unlink(missing_ok=True)
            PROJECTS.pop(target, None)
            save_db()
            context.user_data.pop("selected_project", None)
            return await update.message.reply_text(f"✅ Project #{target} deleted.", reply_markup=HOME_KB)

    if pid and pid in PROJECTS:
        if text == "⬆️ Parent Folder":
            rel = context.user_data.get("file_browser_path", "")
            parent = str(PurePosixPath(rel).parent)
            if parent == ".": parent = ""
            return await show_files(update.effective_message, pid, parent, context)
        if text == "🔄 Refresh Files":
            return await show_files(update.effective_message, pid, context.user_data.get("file_browser_path", ""), context)
        if text == "📄 Create Text File":
            context.user_data["file_action"] = ("create_path", pid, "")
            return await update.message.reply_text("Send new file relative path (e.g. output/result.txt).", reply_markup=ReplyKeyboardRemove())
        if text == "📁 Create Folder":
            context.user_data["file_action"] = ("create_folder", pid, "")
            return await update.message.reply_text("Send new folder relative path (e.g. data/archive).", reply_markup=ReplyKeyboardRemove())
        if text == "📤 Upload File":
            context.user_data["upload_to_project_pid"] = pid
            return await update.message.reply_text("Now send a Document.", reply_markup=files_menu(pid, context.user_data.get("file_browser_path", "")))
        if text == "🗜 Download Project ZIP":
            out = ROOT / f"project_{pid}.zip"
            folder = project_dir(pid)
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for f in folder.rglob("*"):
                    if f.is_file(): z.write(f, f.relative_to(folder))
            with out.open("rb") as f: await update.message.reply_document(f, filename=out.name)
            out.unlink(missing_ok=True)
            return
        if text == "⬅️ Back to Files":
            return await show_files(update.effective_message, pid, context.user_data.get("file_browser_path", ""), context)
        if text == "⬇️ Download Selected File":
            selected = context.user_data.get("selected_file")
            if not selected: return await update.message.reply_text("No file selected.")
            p = safe_file(selected["pid"], selected["path"])
            with p.open("rb") as f: await update.message.reply_document(f, filename=p.name)
            return
        if text == "✏️ Rename Selected":
            selected = context.user_data.get("selected_file")
            if not selected: return await update.message.reply_text("No file selected.")
            context.user_data["file_action"] = ("rename_file", pid, selected["path"])
            return await update.message.reply_text("Send new relative path/name.", reply_markup=ReplyKeyboardRemove())
        if text == "✏️ Edit Selected File":
            selected = context.user_data.get("selected_file")
            if not selected: return await update.message.reply_text("No file selected.")
            p = safe_file(selected["pid"], selected["path"])
            if p.stat().st_size > 1024 * 1024:
                return await update.message.reply_text("❌ Cannot edit files over 1 MB.")
            context.user_data["file_action"] = ("edit", pid, selected["path"])
            return await update.message.reply_text("Send the full new text content.", reply_markup=ReplyKeyboardRemove())
        if text == "🗑 Delete Selected File":
            selected = context.user_data.get("selected_file")
            if not selected: return await update.message.reply_text("No file selected.")
            context.user_data["delete_file_confirm"] = selected["path"]
            return await update.message.reply_text(
                f"⚠️ Delete: {selected['path']}?",
                reply_markup=kb([["✅ Confirm File Delete", "❌ Cancel File Delete"], ["⬅️ Back to Files"]])
            )
        if text == "❌ Cancel File Delete":
            context.user_data.pop("delete_file_confirm", None)
            return await show_files(update.effective_message, pid, context.user_data.get("file_browser_path", ""), context)
        if text == "✅ Confirm File Delete":
            rel = context.user_data.pop("delete_file_confirm", None)
            if rel:
                safe_file(pid, rel).unlink()
                return await update.message.reply_text(f"✅ Deleted: {rel}", reply_markup=files_menu(pid, context.user_data.get("file_browser_path", "")))
        file_item = context.user_data.get("file_button_map", {}).get(text)
        if file_item:
            if file_item["isdir"]:
                return await show_files(update.effective_message, pid, file_item["path"], context)
            return await show_file_actions(update.effective_message, pid, file_item["path"], context)

    await update.effective_message.reply_text(
        "Unrecognized option. Use the fixed keyboard below or send /menu.",
        reply_markup=HOME_KB
    )

async def post_init(app):
    await app.bot.set_my_commands([
        ("start", "Open hosting dashboard"),
        ("menu", "Open main menu"),
        ("projects", "List projects"),
        ("status", "Server status"),
        ("help", "Help"),
    ])
    me = await app.bot.get_me()
    print(f"✅ TELEGRAM CONNECTED — @{me.username}")
    print("✅ BOT RUNNING — send /start on Telegram")

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update): return await deny(update)
    vm = psutil.virtual_memory()
    du = shutil.disk_usage(ROOT)
    running = sum(1 for project_id in PROJECTS if project_running(project_id))
    gpu = "GPU info unavailable"
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            gpu = result.stdout.strip()
    except Exception:
        pass
    await update.effective_message.reply_text(
        f"🖥 VOID HOST — SERVER STATUS\n━━━━━━━━━━━━━━━━━━\n"
        f"Projects: {len(PROJECTS)}\nRunning: {running}\nStopped: {len(PROJECTS)-running}\n"
        f"System RAM: {vm.percent}% ({vm.used/1024**3:.2f}/{vm.total/1024**3:.2f} GB)\n"
        f"Disk Used: {du.used/1024**3:.2f} GB\nDisk Free: {du.free/1024**3:.2f} GB\n\n"
        f"GPU:\n{gpu}",
        reply_markup=HOME_KB
    )

app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
app.add_handler(CommandHandler("start", start_cmd))
app.add_handler(CommandHandler("menu", menu_cmd))
app.add_handler(CommandHandler("help", help_cmd))
app.add_handler(CommandHandler("projects", projects_cmd))
app.add_handler(CommandHandler("status", status_cmd))
app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

print("✅ STEP 4 COMPLETED — Reply Keyboard interface configured (no inline buttons)")


# ========================= RENDER WEB SERVICE + TELEGRAM BOT =========================
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import random
import urllib.request
import urllib.error

PORT = int(os.getenv("PORT", "10000"))

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/health", "/healthz"):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            return
        payload = (
            '{"status":"ok","service":"VOID HOST","telegram_bot":"polling",'
            '"projects":' + str(len(PROJECTS)) + '}'
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        print("[HTTP]", fmt % args, flush=True)

def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, name="render-health", daemon=True)
    thread.start()
    print(f"✅ Render health endpoint listening on 0.0.0.0:{PORT}", flush=True)
    return server


# ========================= SELF-PING KEEPALIVE =========================
KEEPALIVE_MIN_SEC = max(60, int(os.getenv("KEEPALIVE_MIN_SEC", "180")))
KEEPALIVE_MAX_SEC = max(KEEPALIVE_MIN_SEC + 30, int(os.getenv("KEEPALIVE_MAX_SEC", "420")))
KEEPALIVE_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

def _keepalive_loop():
    if not KEEPALIVE_URL:
        print("⚠️ KEEPALIVE: RENDER_EXTERNAL_URL not set — self-ping disabled.", flush=True)
        return
    target = KEEPALIVE_URL + "/health"
    print(f"✅ KEEPALIVE ARMED → {target} (every {KEEPALIVE_MIN_SEC}-{KEEPALIVE_MAX_SEC}s)", flush=True)
    while True:
        delay = random.randint(KEEPALIVE_MIN_SEC, KEEPALIVE_MAX_SEC)
        time.sleep(delay)
        try:
            req = urllib.request.Request(
                target,
                headers={"User-Agent": "VOID-HOST-KeepAlive/1.0"}
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                code = resp.getcode()
            print(f"[KEEPALIVE {now()}] ping OK → HTTP {code} (next in {delay}s)", flush=True)
        except Exception as e:
            print(f"[KEEPALIVE {now()}] ping FAILED → {e}", flush=True)

def start_keepalive():
    t = threading.Thread(target=_keepalive_loop, name="void-keepalive", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    print("=" * 58, flush=True)
    print("                 VOID HOST ADVANCED", flush=True)
    print("                 RENDER READY", flush=True)
    print("=" * 58, flush=True)
    print(f"Python: {sys.version.split()[0]}", flush=True)
    print(f"Projects directory: {PROJECTS_DIR}", flush=True)
    print(f"Existing projects: {len(PROJECTS)}", flush=True)
    print("Starting Render health endpoint...", flush=True)

    health_server = start_health_server()
    start_keepalive()
    print("Connecting to Telegram...", flush=True)

    # Python 3.14 no longer creates a current event loop automatically.
    # python-telegram-bot run_polling() expects one to exist.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app.run_polling(
        drop_pending_updates=True,
        allowed_updates=Update.ALL_TYPES,
        close_loop=False
    )