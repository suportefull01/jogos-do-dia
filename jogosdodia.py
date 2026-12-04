"""Jogos do Dia V16: banners autorizados, HLS VOD + MPEG-TS.
Dependencias: Python 3.10+, requests, pillow e FFmpeg (libx264).
Use a fonte e republice as imagens somente com autorizacao do fornecedor.
"""
import argparse
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image, ImageDraw, ImageOps

URL = 'https://devxp.top/vu/ctvvu/api/sport.php'
BANNER_HOST = 'banners.bytstream.live'
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Linux; Android 9; G011A Build/PI; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/104.0.5112.69 Mobile Safari/537.36',
    'X-Requested-With': 'com.ctv.vv',
    'Upgrade-Insecure-Requests': '1',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.9',
    'Sec-Fetch-Site': 'none', 'Sec-Fetch-Mode': 'navigate',
    'Sec-Fetch-User': '?1', 'Sec-Fetch-Dest': 'document',
    'Accept-Language': 'pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7',
}
W, H, FPS = 1280, 720, 5
OUT = Path(os.getenv('HLS_OUTPUT_DIR') or Path(__file__).resolve().parent / 'hls_tv_brasil').resolve()
STATE = 'programacao.json'
SEG_RE = re.compile(r'seg_[a-f0-9]{24}_[0-9]+\.ts')


def log(msg):
    print(msg, flush=True)


def find_ffmpeg():
    for name in ('ffmpeg.exe', 'ffmpeg'):
        p = Path(__file__).resolve().parent / name
        if p.is_file(): return str(p)
    result = shutil.which('ffmpeg')
    if not result: raise RuntimeError('FFmpeg nao encontrado. Instale-o ou coloque-o ao lado do script.')
    return result


def extract(html):
    m = re.search(r'\bconst\s+banners\s*=\s*', html)
    if not m: raise ValueError('Array banners nao encontrado na fonte.')
    data, _ = json.JSONDecoder().raw_decode(html[m.end():].lstrip())
    if not isinstance(data, list): raise ValueError('Lista de banners invalida.')
    urls = []
    for item in data:
        u = item.get('AdUrl') if isinstance(item, dict) else None
        if not isinstance(u, str): continue
        p = urlparse(u)
        if p.scheme == 'https' and p.hostname == BANNER_HOST and not p.username and not p.password and p.port in (None, 443):
            urls.append(u)
    if not urls: raise ValueError('Nenhum banner encontrado; mantendo a ultima publicacao.')
    if len(urls) > 100: raise ValueError('A fonte excedeu o limite de 100 banners por video.')
    return tuple(urls)


def frame(image):
    image = ImageOps.contain(ImageOps.exif_transpose(image).convert('RGB'), (W, H), Image.Resampling.LANCZOS)
    canvas = Image.new('RGB', (W, H), 'black')
    canvas.paste(image, ((W-image.width)//2, (H-image.height)//2))
    return canvas


def placeholder(label, color):
    im = Image.new('RGB', (W,H), color)
    ImageDraw.Draw(im).text((W//2, H//2), label, fill='white', anchor='mm')
    return im


def download(session, url):
    # Nao segue redirecionamentos para outros servidores e nao tenta contornar bloqueios.
    with session.get(url, timeout=(10,30), stream=True, allow_redirects=False) as r:
        log(f"Consulta de imagem ({urlparse(url).hostname}): HTTP {r.status_code}")
        r.raise_for_status()
        if r.status_code != 200 or not r.headers.get('Content-Type','').lower().startswith('image/'):
            raise ValueError('A fonte nao retornou uma imagem autorizada.')
        data = bytearray()
        for chunk in r.iter_content(65536):
            data.extend(chunk)
            if len(data) > 30*1024*1024: raise ValueError('Imagem excede 30 MB.')
    with Image.open(BytesIO(data)) as im:
        return frame(im)


def collect(stage, args):
    digest = hashlib.sha256()
    digest.update(json.dumps({'schema':'banners-v15','w':W,'h':H,'fps':FPS,'seconds':args.segundos,'segment':args.segmento,'demo':args.demo},sort_keys=True).encode())
    paths = []
    def add(im):
        # Compara os pixels realmente exibidos, inclusive quando a URL nao mudou.
        digest.update(im.tobytes())
        path = stage / f'frame_{len(paths):03d}.png'
        im.save(path, format='PNG', compress_level=1)
        paths.append(path)
    if args.demo:
        add(placeholder('Banner de teste 1', '#274b77'))
        add(placeholder('Banner de teste 2', '#812e39'))
    else:
        with requests.Session() as session:
            # Mesmos cabecalhos do script original, apenas na consulta HTML.
            # Utilize a identificacao do aplicativo somente com autorizacao do fornecedor.
            with session.get(URL, headers=HEADERS, timeout=(10,30), allow_redirects=False) as response:
                log(f"Consulta da lista ({urlparse(URL).hostname}): HTTP {response.status_code}")
                response.raise_for_status()
                if response.status_code != 200: raise ValueError('Resposta inesperada da fonte.')
                urls = extract(response.text)
            for url in urls: add(download(session,url))
    log(f'{len(paths)} banner(s) consultado(s).')
    return paths, digest.hexdigest()


def read_signature(data):
    value = data.get('sha256') if isinstance(data, dict) else None
    return value if isinstance(value,str) and re.fullmatch(r'[a-f0-9]{64}',value) else None


def segments(playlist):
    if '#EXT-X-ENDLIST' not in playlist or '#EXT-X-PLAYLIST-TYPE:VOD' not in playlist:
        raise ValueError('Playlist HLS nao finita.')
    names = [line.strip() for line in playlist.splitlines() if line.strip() and not line.startswith('#')]
    if not names or not all(SEG_RE.fullmatch(n) for n in names): raise ValueError('Segmentos HLS invalidos.')
    return names


def local_signature():
    try:
        names = segments((OUT/'live.m3u8').read_text(encoding='utf-8'))
        if not all((OUT/n).stat().st_size > 0 for n in names): return None
        if (OUT/'live.ts').stat().st_size <= 0: return None
        return read_signature(json.loads((OUT/STATE).read_text(encoding='utf-8')))
    except (OSError, ValueError): return None


def published_signature():
    base = os.getenv('PUBLISHED_BASE_URL','').strip().rstrip('/')
    if not base: return local_signature()
    if urlparse(base).scheme != 'https': raise ValueError('PUBLISHED_BASE_URL deve usar HTTPS.')
    try:
        with requests.get(base+'/'+STATE, params={'v':secrets.token_hex(8)}, headers={'Cache-Control':'no-cache'}, timeout=(5,15)) as r:
            if r.status_code == 404: return None
            r.raise_for_status()
            return read_signature(r.json())
    except (requests.RequestException, ValueError):
        log('Nao foi possivel consultar a assinatura publicada; gerando nova versao.')
        return None


def generate(ffmpeg, stage, paths, args):
    duration = len(paths)*args.segundos
    generation = secrets.token_hex(12)
    gop = args.segmento*FPS
    playlist = stage/'live.m3u8'
    cmd = [ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-y',
           '-f','rawvideo','-pix_fmt','rgb24','-video_size',f'{W}x{H}','-framerate','1','-i','pipe:0',
           '-f','lavfi','-i','anullsrc=channel_layout=stereo:sample_rate=48000',
           '-map','0:v','-map','1:a','-vf',f'fps={FPS}','-c:v','libx264','-preset','veryfast','-threads','2',
           '-pix_fmt','yuv420p','-crf','23','-maxrate','500k','-bufsize','1000k',
           '-g',str(gop),'-keyint_min',str(gop),'-sc_threshold','0','-c:a','aac','-b:a','32k',
           '-t',str(duration),'-f','hls','-hls_time',str(args.segmento),'-hls_list_size','0',
           '-hls_playlist_type','vod','-hls_flags','independent_segments+temp_file',
           '-hls_segment_filename',str(stage/f'seg_{generation}_%d.ts'),str(playlist)]
    log(f'Gerando {duration} segundos em HLS VOD, sem espera em tempo real.')
    with subprocess.Popen(cmd,stdin=subprocess.PIPE) as proc:
        try:
            for path in paths:
                with Image.open(path) as im: raw=im.tobytes()
                for _ in range(args.segundos): proc.stdin.write(raw)
            proc.stdin.close()
            if proc.wait() != 0: raise RuntimeError('Falha ao gerar HLS.')
        finally:
            if proc.poll() is None: proc.kill(); proc.wait()
    names = segments(playlist.read_text(encoding='utf-8'))
    if not all((stage/n).stat().st_size>0 for n in names): raise RuntimeError('Segmentos incompletos.')
    full = stage/'live.ts'
    subprocess.run([ffmpeg,'-hide_banner','-loglevel','error','-y','-i',str(playlist),'-map','0:v:0','-map','0:a:0','-c','copy','-f','mpegts',str(full)],check=True)
    if full.stat().st_size<=0: raise RuntimeError('TS completo vazio.')
    return names, duration


def refresh(args):
    OUT.mkdir(parents=True,exist_ok=True)
    # Pasta temporaria no mesmo volume, mas fora do diretorio publico.
    with tempfile.TemporaryDirectory(prefix='.banners_',dir=OUT.parent) as tmp:
        stage=Path(tmp)
        paths, signature=collect(stage,args)
        previous=published_signature() if args.gerar_uma_vez else local_signature()
        if not args.forcar_geracao and previous==signature:
            log('Banners sem mudancas. Mantendo o video anterior; FFmpeg nao executado.')
            return False
        names,duration=generate(find_ffmpeg(),stage,paths,args)
        (stage/STATE).write_text(json.dumps({'sha256':signature,'banners':len(paths),'duration':duration}),encoding='utf-8')
        for name in names: os.replace(stage/name,OUT/name)
        os.replace(stage/'live.ts',OUT/'live.ts')
        os.replace(stage/'live.m3u8',OUT/'live.m3u8')
        os.replace(stage/STATE,OUT/STATE)
        # No modo local, deixa segmentos antigos por uma hora para quem ja iniciou.
        for p in OUT.glob('seg_*.ts'):
            if SEG_RE.fullmatch(p.name) and p.name not in names and time.time()-p.stat().st_mtime>3600:
                p.unlink(missing_ok=True)
    log(f'Video pronto: {duration}s. {OUT / "live.m3u8"} e {OUT / "live.ts"}')
    return True


def report_change(changed):
    if os.getenv('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf-8') as f:
            f.write('changed='+str(changed).lower()+'\n')


class Handler(SimpleHTTPRequestHandler):
    extensions_map={**SimpleHTTPRequestHandler.extensions_map,'.m3u8':'application/vnd.apple.mpegurl','.ts':'video/mp2t'}
    def send_head(self):
        path=urlparse(self.path).path.lstrip('/')
        if not (path in ('live.m3u8','live.ts',STATE) or SEG_RE.fullmatch(path)) or (OUT/path).is_symlink():
            self.send_error(404); return None
        return super().send_head()
    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('Cache-Control','public, max-age=3600, immutable' if SEG_RE.fullmatch(urlparse(self.path).path.lstrip('/')) else 'no-cache')
        super().end_headers()


def main():
    ap=argparse.ArgumentParser(description='Jogos do Dia V16: banners em HLS VOD e MPEG-TS')
    ap.add_argument('--host',default='127.0.0.1')
    ap.add_argument('--porta',type=int,default=8095)
    ap.add_argument('--segundos',type=int,default=12)
    ap.add_argument('--atualizar',type=int,default=3600)
    ap.add_argument('--segmento',type=int,default=6)
    ap.add_argument('--demo',action='store_true')
    ap.add_argument('--gerar-uma-vez',action='store_true')
    ap.add_argument('--forcar-geracao',action='store_true')
    a=ap.parse_args()
    if min(a.segundos,a.atualizar,a.segmento)<1 or not 1<=a.porta<=65535:
        ap.error('Valores de tempo e porta invalidos.')
    log('JOGOS DO DIA V16 | BANNERS | HLS VOD + MPEG-TS | SEM TOKEN')
    if a.gerar_uma_vez:
        try: report_change(refresh(a))
        except (requests.RequestException, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as e:
            status = getattr(getattr(e,'response',None),'status_code',None)
            log(f'Falha ao atualizar: HTTP {status}. Verifique se a fonte permite acesso e republicacao.' if status else f'Falha ao atualizar: {type(e).__name__}: {e}')
            return 1
        return 0
    OUT.mkdir(parents=True,exist_ok=True)
    server=ThreadingHTTPServer((a.host,a.porta),functools.partial(Handler,directory=str(OUT)))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        while True:
            try: refresh(a)
            except Exception as e: log(f'Falha na consulta; mantendo ultimo video: {type(e).__name__}: {e}')
            a.forcar_geracao=False
            for ext in ('m3u8','ts'): log(f'http://127.0.0.1:{a.porta}/live.{ext}')
            time.sleep(a.atualizar)
    except KeyboardInterrupt: pass
    finally: server.shutdown(); server.server_close()
    return 0


if __name__=='__main__': raise SystemExit(main())
