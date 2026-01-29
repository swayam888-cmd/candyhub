import os
import re
import sys
import datetime
import mimetypes
import html
import threading
import logging
import time
import subprocess
import shutil
import glob
from urllib.parse import unquote
from difflib import SequenceMatcher
from flask import Flask, request, render_template, redirect, url_for, send_from_directory, session, jsonify, make_response
from flask_socketio import SocketIO, emit
from werkzeug.serving import WSGIRequestHandler
import yt_dlp

# CONFIG
WSGIRequestHandler.protocol_version = "HTTP/1.1"

# CHANGED: Enable DEBUG logs to see what is happening
logging.basicConfig(level=logging.DEBUG) 
log = logging.getLogger('werkzeug')
log.setLevel(logging.DEBUG)

app = Flask(__name__)
app.secret_key = 'super_secret_key_village_net'
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024 * 1024 
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading', max_http_buffer_size=1024*1024*1024)

# FOLDERS
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
MOVIE_FOLDER = os.path.join(BASE_DIR, 'static', 'movies')
MUSIC_FOLDER = os.path.join(BASE_DIR, 'static', 'music')
DOWNLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'downloads')
ADMIN_PASSWORD = "chuina"

for f in [MOVIE_FOLDER, MUSIC_FOLDER, DOWNLOAD_FOLDER]:
    os.makedirs(f, exist_ok=True)

# CACHE
FILE_CACHE = {"movies": [], "music": [], "downloads": [], "stats": {}}

# HELPERS
def log_event(message):
    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{timestamp}] {message}", file=sys.stdout, flush=True)

def format_bytes(size):
    if not size: return "0 B"
    power = 2**10
    n = 0
    power_labels = {0 : 'B', 1: 'KB', 2: 'MB', 3: 'GB', 4: 'TB'}
    while size > power:
        size /= power
        n += 1
    return f"{size:.2f} {power_labels[n]}"

def get_duration(path):
    try:
        cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', path]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return float(result.stdout.strip())
    except: return 0

def scan_files():
    def scan(folder, extensions):
        file_list = []
        total_size = 0
        if os.path.exists(folder):
            for f in sorted(os.listdir(folder)):
                if f.startswith('.') or f.endswith('.temp.mp4') or f.endswith('.part'): continue
                if f.lower().endswith(extensions):
                    try:
                        path = os.path.join(folder, f)
                        stat = os.stat(path)
                        f_size = stat.st_size
                        f_date = datetime.datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d')
                        status = "ready"
                        if os.path.exists(path + ".temp.mp4"): status = "optimizing"
                        file_list.append({'name': f, 'size': format_bytes(f_size), 'date': f_date, 'status': status})
                        total_size += f_size
                    except: pass
        return file_list, total_size

    movies, mov_sz = scan(MOVIE_FOLDER, ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v'))
    music, mus_sz = scan(MUSIC_FOLDER, ('.mp3', '.wav', '.m4a', '.flac'))
    downloads, dl_sz = scan(DOWNLOAD_FOLDER, ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.mp3', '.m4a'))

    FILE_CACHE["movies"] = movies
    FILE_CACHE["music"] = music
    FILE_CACHE["downloads"] = downloads
    FILE_CACHE["stats"] = {"movies": format_bytes(mov_sz), "music": format_bytes(mus_sz), "downloads": format_bytes(dl_sz), "total": format_bytes(mov_sz + mus_sz + dl_sz)}
    socketio.emit('refresh_library')

scan_files()

# --- SERVER SIDE OPTIMIZER ---
def optimize_video(path, is_bulk=False):
    try:
        filename = os.path.basename(path)
        log_event(f"⚙️ Fixing: {filename}")
        target_path = os.path.splitext(path)[0] + ".mp4"
        temp_path = target_path + ".temp.mp4"
        total_duration = get_duration(path) or 1
        if not is_bulk: socketio.emit('opt_progress', {'msg': f'⚙️ Converting: {filename}', 'percent': 10})
        cmd = ['ffmpeg', '-y', '-i', path, '-c:v', 'libx264', '-profile:v', 'baseline', '-level', '3.0', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k', '-ac', '2', '-movflags', '+faststart', temp_path]
        process = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True)
        while True:
            line = process.stderr.readline()
            if not line: break
            time_match = re.search(r'time=(\d+):(\d+):(\d+).(\d+)', line)
            if time_match and not is_bulk:
                h, m, s, ms = map(int, time_match.groups())
                percent = min(int(((h*3600 + m*60 + s) / total_duration) * 100), 99)
                socketio.emit('opt_progress', {'msg': f'⚙️ Converting: {percent}%', 'percent': percent})
        process.wait()
        if process.returncode == 0 and os.path.exists(temp_path):
            if path != target_path and os.path.exists(path): os.remove(path)
            os.replace(temp_path, target_path)
            if not is_bulk: 
                socketio.emit('opt_progress', {'msg': '✅ Done!', 'percent': 100})
                time.sleep(1)
                socketio.emit('opt_hide')
                scan_files()
    except Exception as e:
        log_event(f"⚠️ Error: {e}")
        if not is_bulk: socketio.emit('opt_hide')

# --- DOWNLOADER ---
def run_download(link, quality_id):
    try:
        log_event(f"📥 Downloading: {link} ({quality_id})")
        
        base_opts = {
            'quiet': True,
            'no_warnings': True,
            'remote_components': ['ejs:github']
        }

        with yt_dlp.YoutubeDL(base_opts) as ydl:
            info = ydl.extract_info(link, download=False)
            clean_title = re.sub(r'[^\w\s-]', '', info['title']).strip().replace(' ', '_')
        out_template = os.path.join(DOWNLOAD_FOLDER, f"{clean_title}.%(ext)s")
        
        opts = {
            'outtmpl': out_template, 
            'quiet': True, 
            'no_warnings': True, 
            'ignoreerrors': True,
            'merge_output_format': 'mp4',
            'check_formats': False,
            'format_sort': ['res:' + quality_id, 'ext:mp4:m4a'],
            'remote_components': ['ejs:github']
        }
        
        if quality_id == 'audio':
            opts.update({'format': 'bestaudio/best', 'postprocessors': [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3'}]})
        else:
            opts.update({'format': f"bestvideo[height<={quality_id}]+bestaudio/best[height<={quality_id}]/best"})

        def progress_hook(d):
            if d['status'] == 'downloading':
                p = d.get('_percent_str', '0%').replace('\x1b[0;94m', '').replace('\x1b[0m', '')
                socketio.emit('dl_progress', {'percent': p, 'msg': 'Downloading...', 'size_str': f"{format_bytes(d.get('downloaded_bytes',0))} / {format_bytes(d.get('total_bytes_estimate',0))}"})
            elif d['status'] == 'finished':
                socketio.emit('dl_progress', {'msg': '✂️ Remuxing...', 'percent': '100%'})

        opts['progress_hooks'] = [progress_hook]
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([link])
            
        base_name = os.path.join(DOWNLOAD_FOLDER, clean_title)
        found_files = glob.glob(f"{base_name}*")
        valid_files = [f for f in found_files if not f.endswith('.part')]
        
        if valid_files:
            final_file = valid_files[0]
            if not (final_file.endswith('.mp4') or final_file.endswith('.mp3')):
                optimize_video(final_file)

        socketio.emit('dl_complete', {'msg': '✅ Download Complete!'})
        scan_files()
        
    except Exception as e:
        log_event(f"❌ DL Fail: {e}")
        socketio.emit('dl_complete', {'msg': '❌ Failed', 'error': True})

@socketio.on('fetch_info')
def handle_info(data):
    ydl_opts = {
        'quiet': True, 
        'noplaylist': True,
        'remote_components': ['ejs:github']
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            i = ydl.extract_info(data.get('url'), download=False)
            d = i.get('duration', 0)
            res = {'title': i.get('title'), 'thumbnail': i.get('thumbnail'), 'sizes': {
                '1080': f"{(3000*d)/8192:.1f}MB", '720': f"{(1500*d)/8192:.1f}MB", 
                '480': f"{(800*d)/8192:.1f}MB", '360': f"{(500*d)/8192:.1f}MB", 'audio': 'MP3'
            }}
            socketio.emit('info_result', res)
    except Exception as e:
        socketio.emit('info_result', {'error': str(e)})

@socketio.on('start_download')
def handle_start(data): threading.Thread(target=run_download, args=(data.get('url'), data.get('quality'))).start()

# --- ROUTES ---
@app.route('/')
def home(): return render_template('index.html', page='dashboard')

@app.route('/api/content')
def get_content(): return jsonify(FILE_CACHE)

@app.route('/api/time')
def get_server_time():
    return jsonify({'time': time.time() * 1000})

@app.route('/upload', methods=['POST'])
def upload():
    file = request.files.get('file')
    target = request.form.get('target')
    opt_mode = request.form.get('opt_mode', 'none')

    if file and target:
        name, ext = os.path.splitext(file.filename)
        clean = re.sub(r'[^\w\s-]', '', name).strip().replace(' ', '_')
        filename = f"{clean}{ext.lower()}"
        folder = MOVIE_FOLDER if target == 'movies' else (MUSIC_FOLDER if target == 'music' else DOWNLOAD_FOLDER)
        
        path = os.path.join(folder, filename)
        file.save(path)
        log_event(f"☁️ Uploaded: {filename} (Mode: {opt_mode})")
        
        if opt_mode == 'server' and target == 'movies' and filename.endswith(('.mp4', '.mkv', '.mov', '.webm')):
            threading.Thread(target=optimize_video, args=(path,)).start()
        elif opt_mode == 'none':
            log_event(f"ℹ️ Skipping Optimization for {filename}")
            
        scan_files()
        return jsonify({"status": "success", "msg": "✅ Uploaded!"})
    return jsonify({"status": "error", "msg": "Invalid Request"})

@app.route('/stream/<type>/<path:filename>')
def stream_file(type, filename):
    folder = MOVIE_FOLDER if type == 'movie' else (MUSIC_FOLDER if type == 'music' else DOWNLOAD_FOLDER)
    return send_from_directory(folder, unquote(filename), conditional=True)

@app.route('/download/<type>/<filename>')
def download_file(type, filename):
    folder = MOVIE_FOLDER if type == 'movie' else (MUSIC_FOLDER if type == 'music' else DOWNLOAD_FOLDER)
    return send_from_directory(folder, unquote(filename), as_attachment=True)

@socketio.on('get_server_time')
def handle_time(data):
    emit('server_time', {'server_time': time.time() * 1000, 'client_ts': data.get('client_ts')})

@socketio.on('dj_play')
def handle_dj(data): 
    start_time = (time.time() * 1000) + 3000
    data['start_at'] = start_time
    emit('trigger_audio', data, broadcast=True)

@socketio.on('dj_sync')
def handle_sync(data): emit('trigger_sync', data, broadcast=True, include_self=False)

@app.route('/admin', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST' and request.form.get('password') == ADMIN_PASSWORD:
        session['logged_in'] = True
        return redirect(url_for('admin_panel'))
    return render_template('index.html', page='login')

@app.route('/admin/panel')
def admin_panel():
    if not session.get('logged_in'): return redirect(url_for('admin_login'))
    return render_template('index.html', page='admin', data=FILE_CACHE)

@app.route('/admin/fix_library')
def fix_library():
    threading.Thread(target=run_bulk_fix).start()
    return redirect(url_for('admin_panel'))

@app.route('/delete/<type>/<filename>')
def delete_file(type, filename):
    folder = MOVIE_FOLDER if type == 'movies' else (MUSIC_FOLDER if type == 'music' else DOWNLOAD_FOLDER)
    path = os.path.join(folder, unquote(filename))
    if os.path.exists(path): os.remove(path)
    scan_files()
    return redirect(url_for('admin_panel'))

@app.route('/logout')
def logout(): session.pop('logged_in', None); return redirect(url_for('home'))

if __name__ == '__main__':
    print("🚀 Server Started (V152.1 Debug Enabled)...", flush=True)
    # CHANGED: debug=True to show logs
    socketio.run(app, host='0.0.0.0', port=8000, debug=True)