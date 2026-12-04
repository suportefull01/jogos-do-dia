# Canal Jogos do Dia - Python 3.10+ (Windows / Linux)
# pip install pillow requests tzdata
# FFmpeg com libx264 deve estar instalado e no PATH.
# python canal_tv_brasil.py
# Versão 14: HLS VOD + MPEG-TS; consulta horária, geração somente se houver mudança.
# python jogosdodia.py                 -> servidor local + atualização automática
# python jogosdodia.py --gerar-uma-vez  -> gera arquivos HLS e encerra (cron/hospedagem estática)
# Em hospedagem: configure APITO_FINAL_TOKEN, HOST_CANAL=0.0.0.0, PORT e PUBLIC_BASE_URL.
# A pasta hls_tv_brasil recebe live.m3u8, live.ts e segmentos .ts (não gera MP4).
import os, time, threading, subprocess, logging, functools, shutil, io
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from collections import defaultdict
from urllib.parse import urlsplit, parse_qs
import re, secrets, tempfile, sys, hashlib, json
import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter

W,H=1280,720
TZ=ZoneInfo(os.getenv('TZ_CANAL','America/Sao_Paulo'))
FFMPEG=os.getenv('FFMPEG') or shutil.which('ffmpeg')
BASE='https://apitofinal.fun/api/futebol/hoje'
TOKEN=''
API_INPUT=os.getenv('APITO_FINAL_URL') or os.getenv('APITO_FINAL_TOKEN','')
PUBLIC_BASE=''
CHANNEL_ID=secrets.token_hex(16)
# O token é solicitado ao iniciar; opcionalmente use APITO_FINAL_TOKEN. Não é salvo em disco.
PORT=int(os.getenv('PORT','8095'))
if not 0 <= PORT <= 65535:
    raise SystemExit('PORT precisa estar entre 0 e 65535.')
INTERVAL=max(60,int(os.getenv('ATUALIZAR_SEGUNDOS','3600')))
SLIDE=max(6,int(os.getenv('SLIDE_SEGUNDOS','10')))
OUT=Path(os.getenv('HLS_OUTPUT_DIR',str(Path(__file__).resolve().parent/'hls_tv_brasil'))).resolve()
RETENTION=max(3600,int(os.getenv('HLS_RETER_SEGUNDOS','7200')))
HOST=os.getenv('HOST_CANAL','127.0.0.1')
LOCK=threading.Lock()
STATE={'day':None,'games':[],'updated':None,'notice':'Consultando a programação…'}
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')

@functools.lru_cache(maxsize=64)
def font(n,bold=False):
    windows=Path(os.environ.get('WINDIR', 'C:/Windows'))/'Fonts'
    candidates=[windows/('arialbd.ttf' if bold else 'arial.ttf'),
                windows/('segoeuib.ttf' if bold else 'segoeui.ttf'),
                'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf',
                Path('/usr/share/fonts/truetype/dejavu')/('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf')]
    for candidate in candidates:
        try: return ImageFont.truetype(str(candidate),n)
        except OSError: pass
    return ImageFont.load_default(size=n)

class APIError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def parse_api_input(value):
    """Aceita URL HTTPS oficial ou token isolado; nunca aceita outro servidor."""
    value=value.strip().strip('\"\'').strip()
    # Aceita também URL copiada em formato Markdown.
    match=re.fullmatch(r'\[[^\]]*\]\((https://[^\s)]+)\)\.?',value)
    if match: value=match.group(1)
    if value.startswith(('https://','http://')):
        try:
            parsed=urlsplit(value)
            if (parsed.scheme!='https' or parsed.netloc.lower() not in ('apitofinal.fun','www.apitofinal.fun')
                or parsed.path.rstrip('/')!='/api/futebol/hoje' or parsed.fragment):
                raise ValueError()
            tokens=parse_qs(parsed.query).get('token',[])
            if len(tokens)!=1: raise ValueError()
            value=tokens[0].strip()
        except ValueError:
            raise ValueError('Use a URL HTTPS oficial /api/futebol/hoje?token=...') from None
    if not re.fullmatch(r'[A-Za-z0-9_.~-]+',value):
        raise ValueError('URL ou token inválido. Copie novamente do painel da API.')
    return value


def require_token():
    global TOKEN, API_INPUT
    if TOKEN: return TOKEN
    print('\n=== CONFIGURAÇÃO DA API APITO FINAL ===',flush=True)
    print('Adquira sua chave em: https://apitofinal.fun/',flush=True)
    print('Cole a URL completa ou somente o token. Exemplo:',flush=True)
    print('https://apitofinal.fun/api/futebol/hoje?token=SEU_TOKEN',flush=True)
    print('A entrada é visível. Não compartilhe prints com a chave.',flush=True)
    while not TOKEN:
        try:
            value=API_INPUT or input('URL da API ou token: ')
            API_INPUT=''
            TOKEN=parse_api_input(value)
        except ValueError as ex:
            print(ex,flush=True)
        except (EOFError, KeyboardInterrupt):
            raise SystemExit('\nEntrada cancelada.') from None
    print(f'Chave recebida ({len(TOKEN)} caracteres). Validando...',flush=True)
    return TOKEN


def api_get(url):
    if not TOKEN:
        raise APIError(401, 'Nenhum token informado.')
    # Query string, exatamente como na URL oferecida pela API.
    # Não propaga exceções de requests que possam conter a URL secreta.
    try:
        r = requests.get(url, params={'token': TOKEN}, headers={'Accept': 'application/json',
                                   'User-Agent': 'GuiaTVBrasil/8.0'},
                         timeout=(8, 25), allow_redirects=False)
    except requests.RequestException:
        raise APIError(0, 'Falha de conexão com Apito Final. Confira sua internet.') from None
    if r.status_code != 200:
        try:
            body = r.json()
            detail = str(body.get('error', '')) if isinstance(body, dict) else ''
        except ValueError:
            detail = ''
        # Nunca mostrar a chave em mensagens de erro ou logs.
        detail = ''  # Não exibe conteúdo potencialmente sensível da resposta.
        reason = {401: 'Token inválido, ausente ou conta desativada.',
                  403: 'Plano expirado ou sem acesso ao produto Esportes.',
                  429: 'Limite de requisições atingido.'}.get(r.status_code, 'Falha na resposta da API.')
        raise APIError(r.status_code, f'HTTP {r.status_code}: {reason}' + (f' Servidor: {detail}' if detail else ''))
    try:
        return r.json()
    except ValueError:
        raise APIError(200, 'A API retornou conteúdo que não é JSON.') from None


def query(day):
    if day != datetime.now(TZ).date():
        raise ValueError('A rota /hoje só consulta o dia corrente.')
    obj = api_get(BASE)
    if not isinstance(obj,list):
        raise ValueError('Resposta inesperada: esperava uma lista de jogos.')
    if obj and not any(isinstance(g,dict) and 'time1' in g and 'time2' in g and 'canais' in g for g in obj):
        raise ValueError('Formato de partidas diferente do documentado (time1, time2, canais).')
    logging.info('Apito Final %s: %d partidas recebidas',day,len(obj))
    return obj


def validate_startup():
    """Valida a rota de futebol antes de iniciar o vídeo; permite corrigir a chave."""
    global TOKEN
    while True:
        require_token()
        today = datetime.now(TZ).date()
        try:
            payload = query(today)
        except APIError as ex:
            print(f'\nFalha na API: {ex}', flush=True)
            if ex.status in (401, 403):
                # /status é uma rota oficial disponível para qualquer token.
                try:
                    api_get('https://apitofinal.fun/api/status')
                    print('A rota de status aceitou o token, mas a rota de futebol o recusou.', flush=True)
                    print('Confira se o token tem acesso ao produto Esportes.', flush=True)
                except APIError as status_error:
                    print(f'Consulta de status: {status_error}', flush=True)
                except requests.RequestException:
                    print('Não foi possível consultar o status da chave.', flush=True)
                print('Confira a chave e a validade em https://apitofinal.fun/ ou teste em /docs.', flush=True)
                TOKEN = ''
                print('Informe outro token. Ctrl+C encerra.', flush=True)
                continue
        except requests.RequestException as ex:
            print(f'Falha de conexão com a API ({type(ex).__name__}). Confira a internet.', flush=True)
        except ValueError as ex:
            print(f'Falha na resposta: {ex}', flush=True)
        else:
            print(f'API autorizada! {len(payload)} partida(s) recebida(s).\n', flush=True)
            return today, payload
        try:
            choice = input('Enter para tentar novamente; T para trocar token; S para sair: ').strip().lower()
        except (EOFError, KeyboardInterrupt):
            raise SystemExit('\nEntrada cancelada.') from None
        if choice == 's':
            raise SystemExit('Programa encerrado.')
        if choice == 't':
            TOKEN = ''


def normalize(payload,day):
    import re, unicodedata
    from urllib.parse import urljoin
    def clean(v): return v.strip() if isinstance(v,str) else ''
    def plain(v): return ''.join(c for c in unicodedata.normalize('NFKD',v.casefold()) if not unicodedata.combining(c))
    def img(v):
        v=clean(v)
        return urljoin(BASE,v) if v else None
    unknown={'','a confirmar','nao informado','nao informada','sem transmissao','sem canal','indefinido','a definir','n/a','null','nenhum','-', 'tbd'}
    # A API de programação brasileira não possui campo de país no exemplo documentado.
    # Aceita apenas nomes conhecidos do mercado BR; não deduz canais por campeonato.
    allowed=r'^(?:espn(?:\s*(?:[1-6]|brasil|extra))?|sportv(?:\s*[1-4])?|premiere(?:\s*(?:[1-9]|clubes|futebol clube))?|(?:rede |tv )?globo(?:play)?|ge\s*tv|ge\.globo|caze\s*tv|record(?:\s*(?:tv|news))?|sbt|band(?:sports| sports)?|disney\s*\+(?:\s*(?:premium|padrao|standard))?|(?:amazon\s*)?prime\s*video|paramount\s*\+|hbo\s*max|max|tnt(?:\s*sports)?|space|canal\s*goat|goat|nosso\s*futebol(?:\s*\+)?|sportynet|xsports|dazn|onefootball|apple\s*tv(?:\s*\+)?|mls\s*season\s*pass|cbf\s*tv|tv\s*brasil|canal\s*gol\s*brasil|canal\s*brasil|youtube\s*(?:da |do |de )?(?:sportynet|cazetv|caze tv|espn brasil|ge tv|canal goat)|(?:sportynet|cazetv|caze tv|ge tv|canal goat|tnt sports|somos fox)\s*youtube)(?:\s*\([^)]*\))?$'
    for row in payload:
        if not isinstance(row,dict): continue
        h,a=clean(row.get('time1')),clean(row.get('time2'))
        if not h or not a: continue
        league=clean(row.get('competicao')) or 'Futebol'
        hour=clean(row.get('horario')).lower().replace('h',':')
        try: hour=datetime.strptime(hour,'%H:%M').strftime('%H:%M')
        except ValueError: continue
        value=clean(row.get('data_jogo'))
        if value and value.lower() not in ('hoje','today'):
            parsed=None
            for fmt in ('%d/%m/%Y','%Y-%m-%d','%d/%m'):
                try:
                    parsed=datetime.strptime(value,fmt).date()
                    if fmt=='%d/%m': parsed=parsed.replace(year=day.year)
                    break
                except ValueError: pass
            if parsed!=day: continue
        channels=[]
        raw=row.get('canais') or []
        if isinstance(raw,str): raw=[raw]
        if not isinstance(raw,list): continue
        for item in raw:
            ch=clean(item.get('nome') if isinstance(item,dict) else item)
            if plain(ch) in unknown: continue
            # Se houver país explícito, respeita-o. Se não, usa a lista local.
            country=plain(clean(item.get('pais') or item.get('country'))) if isinstance(item,dict) else ''
            if country and country not in ('br','bra','brasil','brazil','pt-br'): continue
            if not country and not re.fullmatch(allowed,plain(ch)): continue
            if plain(ch) not in {plain(c) for c in channels}: channels.append(ch)
        if not channels: continue
        raw_status=plain(clean(row.get('status')))
        st='FT' if raw_status in ('encerrado','finalizado','finished','fim de jogo') else 'LIVE' if raw_status in ('ao vivo','ao_vivo','live','em andamento') else 'PST' if 'adiado' in raw_status else 'CANC' if 'cancelado' in raw_status else ''
        if st in ('PST','CANC'): continue
        ident='|'.join([day.isoformat(),plain(league),plain(h),plain(a)])
        yield {'id':ident,'home':h,'away':a,'league':league,'time':hour,'date':day,'status':st,'channels':channels,
               'home_url':img(row.get('img_time1_url')),'away_url':img(row.get('img_time2_url')),'league_url':img(row.get('img_competicao_url'))}

@functools.lru_cache(maxsize=2048)
def load_badge(url):
    if not url or not url.startswith('https://'): return None
    try:
        with requests.get(url, timeout=(4, 7), stream=True) as r:
            r.raise_for_status()
            data=bytearray()
            for chunk in r.iter_content(65536):
                data.extend(chunk)
                if len(data)>3_000_000: raise ValueError('Imagem muito grande')
        with Image.open(io.BytesIO(data)) as source:
            source.thumbnail((230,230),Image.Resampling.LANCZOS)
            return source.convert('RGBA')
    except Exception as ex:
        logging.warning('Escudo indisponível (%s)',type(ex).__name__)
        return None

def normalized_games(day, payload):
    games={}
    for g in normalize(payload,day):
        if g['id'] in games:
            g['channels']=list(dict.fromkeys(games[g['id']]['channels']+g['channels']))
        games[g['id']]=g
    for g in games.values():
        g['channels']=sorted(g['channels'],key=lambda c:(c.casefold(),c))
    return sorted(games.values(),key=lambda g:(g['time'],g['league'],g['home'],g['away'],g['id']))

def collect(day, payload=None, ordered=None):
    if payload is None:
        payload=query(day)
    if ordered is None: ordered=normalized_games(day,payload)
    logging.info('%s: %d partidas recebidas, %d com canais identificados',day,len(payload),len(ordered))
    with LOCK:
        previous={g['id']:g for g in STATE['games']} if STATE['day']==day else {}
        for g in ordered:
            for k in ('home','away','league'):
                prior=previous.get(g['id'],{})
                g[k+'_badge']=prior.get(k+'_badge') if prior.get(k+'_url')==g[k+'_url'] else None
        STATE.update(day=day,games=ordered,updated=datetime.now(TZ),notice='')
    urls=sorted({g[k] for g in ordered for k in ('home_url','away_url','league_url') if g[k]})
    with ThreadPoolExecutor(max_workers=8) as pool:
        images=dict(zip(urls,pool.map(load_badge,urls)))
    if any(im is None for im in images.values()): load_badge.cache_clear()
    enriched=[]
    for g in ordered:
        item=g.copy()
        for k in ('home','away','league'):
            item[k+'_badge']=images.get(g[k+'_url']) or g.get(k+'_badge')
        enriched.append(item)
    return enriched,0,{g['id'] for g in ordered}

def fit(draw,text,maxwidth,size,bold=False,minimum=18):
    text=str(text)
    for s in range(size,minimum-1,-1):
        f=font(s,bold)
        if draw.textlength(text,font=f)<=maxwidth: return text,f
    f=font(minimum,bold)
    while text and draw.textlength(text+'…',font=f)>maxwidth: text=text[:-1]
    return text+'…',f

@functools.lru_cache(maxsize=1)
def background():
    # Gradiente e luzes difusas, desenhados pelo próprio Python.
    im=Image.new('RGB',(W,H)); d=ImageDraw.Draw(im)
    for y in range(H):
        t=y/H
        d.line((0,y,W,y),fill=(int(9+4*t),int(20+13*t),int(43+12*t)))
    glow=Image.new('RGB',(W,H)); gd=ImageDraw.Draw(glow)
    gd.ellipse((-200,-250,580,570),fill=(10,86,150))
    gd.ellipse((780,100,1500,900),fill=(16,91,128))
    gd.ellipse((550,-240,1050,280),fill=(65,37,98))
    glow=glow.filter(ImageFilter.GaussianBlur(110))
    from PIL import ImageChops
    im=ImageChops.add(im,glow)
    d=ImageDraw.Draw(im)
    for x in range(-600,1800,105):
        d.line((x,720,x+620,0),fill='#20405e',width=1)
    return im

@functools.lru_cache(maxsize=8)
def panel(w,h):
    im=Image.new('RGB',(w,h)); d=ImageDraw.Draw(im)
    for y in range(h):
        t=y/max(1,h-1)
        if t<.38:
            q=t/.38; c=tuple(int(a+(b-a)*q) for a,b in zip((49,145,208),(23,83,163)))
        else:
            q=(t-.38)/.62; c=tuple(int(a+(b-a)*q) for a,b in zip((22,76,153),(10,35,91)))
        d.line((0,y,w,y),fill=c)
    d.polygon([(0,0),(w,0),(w,int(h*.24)),(0,int(h*.53))],fill='#3889c7')
    d.rounded_rectangle((1,1,w-2,h-2),radius=29,outline='#8fcefc',width=2)
    d.line((32,h-8,w-32,h-8),fill='#67d7ff',width=3)
    mask=Image.new('L',(w,h)); ImageDraw.Draw(mask).rounded_rectangle((0,0,w-1,h-1),radius=29,fill=255)
    return im,mask

def centered(d, text, x,y,width,size,fill='white',minimum=18):
    t,f=fit(d,text,width,size,True,minimum)
    d.text((x,y),t,font=f,fill=fill,anchor='mm')

def badge(im,d,img,name,cx,cy,side=164):
    if img:
        logo=img.copy(); logo.thumbnail((side,side),Image.Resampling.LANCZOS)
        pos=(cx-logo.width//2,cy-logo.height//2)
        im.paste(logo,pos,logo)
    else:
        r=max(14,min(58,side//2))
        d.rounded_rectangle((cx-r,cy-r,cx+r,cy+r),radius=max(7,r//2),fill='#153c69',outline='#95d6ff',width=2)
        initials=''.join(w[0] for w in name.split()[:3]).upper() or '?'
        centered(d,initials,cx,cy,2*r-5,max(12,int(r*.72)),minimum=10)

def game_card(im,d,g,x,y,w=584,h=236):
    # Cartão independente: campeonato, escudos, nomes, hora e emissoras.
    d.rounded_rectangle((x+3,y+5,x+w+3,y+h+5),radius=22,fill='#030d20')
    tile,mask=panel(w,h); im.paste(tile,(x,y),mask)
    d.rounded_rectangle((x+12,y+9,x+w-12,y+45),radius=13,fill='#102b53')
    badge(im,d,g.get('league_badge'),g['league'],x+34,y+27,25)
    centered(d,g['league'].upper(),x+w//2+10,y+27,w-100,19,'#e3f5ff',minimum=12)
    cx=x+w//2
    for k,px in [('home',x+128),('away',x+w-128)]:
        badge(im,d,g.get(k+'_badge'),g[k],px,y+91,75)
        centered(d,g[k].upper(),px,y+146,224,21,minimum=13)
    centered(d,'×',cx,y+87,54,31,'#bce9ff',minimum=18)
    centered(d,g['time'],cx,y+119,110,25,'#ffffff',minimum=13)
    status={'FT':'ENCERRADO','AET':'ENCERRADO','PEN':'ENCERRADO','LIVE':'EM ANDAMENTO','PST':'ADIADO','POST':'ADIADO','CANC':'CANCELADO'}.get(g['status'].upper(),'HORÁRIO DE BRASÍLIA')
    centered(d,status,cx,y+172,w-40,14,'#c6e9ff',minimum=12)
    d.rounded_rectangle((x+12,y+187,x+w-12,y+223),radius=12,fill='#071b38')
    centered(d,'TV: '+' / '.join(g['channels']),cx,y+205,w-48,21,'#80edff',minimum=13)

def render(state, now, tick=0, demo=False):
    im=background().copy(); d=ImageDraw.Draw(im)
    day=state.get('day') or now.date()
    games=[g for g in state.get('games',[]) if g.get('channels')]
    total=max(1,(len(games)+3)//4); page=(tick//SLIDE)%total
    d.rectangle((0,0,W,7),fill='#45d9fa')
    d.text((43,24),'JOGOS DO DIA',font=font(43,True),fill='white')
    d.text((46,82),f'{day:%d/%m/%Y}  •  {len(games)} jogos com transmissão identificada',font=font(20),fill='#bed7eb')
    d.rounded_rectangle((1030,25,1234,68),radius=20,fill='#112b48',outline='#397597',width=1)
    d.ellipse((1047,40,1060,53),fill='#ff6a70')
    d.text((1073,46),'PRÉVIA' if demo else 'GUIA DO DIA',anchor='lm',font=font(18,True),fill='white')
    d.text((1234,105),'Atualizado '+(state.get('updated') or now).strftime('%H:%M'),anchor='rm',font=font(20,True),fill='white')
    if games:
        for i,g in enumerate(games[page*4:page*4+4]):
            game_card(im,d,g,46+(i%2)*604,140+(i//2)*252)
    else:
        d.rounded_rectangle((46,140,1234,628),radius=30,fill='#0b203d',outline='#397597',width=2)
        centered(d,'SEM TRANSMISSÕES IDENTIFICADAS' if state.get('updated') else ('FALHA NA CONSULTA' if 'Falha' in state.get('notice','') else 'CONSULTANDO A PROGRAMAÇÃO'),640,340,1100,37,minimum=24)
        centered(d,'Somente jogos com canal no Brasil são exibidos.',640,395,1100,24,'#bce9ff')
        centered(d,f'A consulta é renovada a cada {INTERVAL//60} min.',640,440,1100,20,'#bce9ff')
    note=state.get('notice')
    if note:
        t,f=fit(d,note,930,18); d.text((46,662),t,font=f,fill='#bad0e3')
    d.text((1234,662),f'{page+1:02d} / {total:02d}',anchor='ra',font=font(20,True),fill='#6be6ff')
    d.rounded_rectangle((46,696,1234,703),radius=4,fill='#274460')
    d.rounded_rectangle((46,696,46+max(7,int(1188*(tick%SLIDE+1)/SLIDE)),703),radius=4,fill='#54d9ff')
    return im

class Handler(SimpleHTTPRequestHandler):
    extensions_map={**SimpleHTTPRequestHandler.extensions_map,'.m3u8':'application/vnd.apple.mpegurl','.ts':'video/mp2t'}

    def send_head(self):
        try: path=urlsplit(getattr(self,'path','')).path
        except ValueError: self.send_error(400); return None
        if not (path in ('/live.m3u8','/live.ts') or re.fullmatch(r'/seg_(?:[0-9a-f]{24}_)?[0-9]+\.ts',path)):
            self.send_error(404); return None
        file=OUT/path.lstrip('/')
        if file.is_symlink() or file.resolve().parent!=OUT.resolve():
            self.send_error(404); return None
        return super().send_head()

    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('X-Guia-Canal',CHANNEL_ID)
        if getattr(self,'path','').split('?')[0] in ('/live.m3u8','/live.ts'):
            self.send_header('Cache-Control','no-store')
        elif re.fullmatch(r'/seg_[0-9a-f]{24}_[0-9]+\.ts',getattr(self,'path','').split('?')[0]):
            self.send_header('Cache-Control','public, max-age=31536000, immutable')
        super().end_headers()
    def list_directory(self,path): self.send_error(403); return None
    def log_message(self,*args): pass


def parse_public_base(value):
    value=value.strip().rstrip('/')
    if not value: return ''
    u=urlsplit(value)
    if (u.scheme!='https' or not u.hostname or u.username or u.password or
        u.query or u.fragment or u.path or any(c.isspace() for c in value)):
        raise ValueError('Informe apenas o domínio HTTPS da hospedagem, sem caminho ou parâmetros.')
    return value


def configure_public():
    global PUBLIC_BASE
    print('\n=== ENDEREÇO PÚBLICO (OPCIONAL) ===',flush=True)
    print('Use um domínio HTTPS já configurado em uma hospedagem autorizada.',flush=True)
    print('A hospedagem precisa encaminhar as requisições ao servidor HLS.',flush=True)
    print('Sem hospedagem, pressione Enter para usar somente o endereço local.',flush=True)
    value=os.getenv('PUBLIC_BASE_URL')
    if value is None and not sys.stdin.isatty(): value='' 
    while True:
        try:
            PUBLIC_BASE=parse_public_base(value if value is not None else input('Domínio público HTTPS: '))
            return
        except ValueError as ex:
            print(ex,flush=True); value=None
        except (EOFError, KeyboardInterrupt):
            raise SystemExit('\nEntrada cancelada.') from None


def announce_links():
    # A playlist é publicada somente depois que todos os segmentos estão completos.
    local=f'http://127.0.0.1:{PORT}'
    print('\n========== LINKS DO CANAL ==========',flush=True)
    print(f'HLS local: {local}/live.m3u8',flush=True)
    print(f'TS local:  {local}/live.ts',flush=True)
    if not PUBLIC_BASE:
        print('HLS e TS públicos: indisponíveis (nenhuma hospedagem configurada).',flush=True)
        return
    try:
        r=requests.get(PUBLIC_BASE+'/live.m3u8',timeout=(5,10),allow_redirects=False)
        ok=(r.status_code==200 and r.headers.get('X-Guia-Canal')==CHANNEL_ID
            and r.text.startswith('#EXTM3U'))
    except requests.RequestException:
        ok=False
    try:
        r=requests.head(PUBLIC_BASE+'/live.ts',timeout=(5,10),allow_redirects=False)
        ts_ok=(r.status_code==200 and r.headers.get('X-Guia-Canal')==CHANNEL_ID
               and r.headers.get('Content-Type','').split(';')[0].strip()=='video/mp2t'
               and int(r.headers.get('Content-Length','0'))>0)
    except (requests.RequestException,ValueError):
        ts_ok=False
    print(f'HLS público: {PUBLIC_BASE}/live.m3u8',flush=True)
    print('HLS: acesso público verificado.' if ok else 'HLS: acesso público NÃO confirmado.',flush=True)
    print(f'TS público:  {PUBLIC_BASE}/live.ts',flush=True)
    print('TS: acesso público verificado.' if ts_ok else 'TS: acesso público NÃO confirmado.',flush=True)


def start_http():
    global PORT
    # Tenta portas alternativas apenas em erros de acesso/porta ocupada.
    # A porta 0 pede uma porta livre ao próprio sistema operacional.
    import errno
    preferred=PORT
    candidates=list(dict.fromkeys([preferred,8095,8096,8097,8098,8100,8888,18080,0]))
    handler=functools.partial(Handler,directory=str(OUT))
    for candidate in candidates:
        try:
            server=ThreadingHTTPServer((HOST,candidate),handler)
        except OSError as ex:
            if (getattr(ex,'winerror',None) not in (10013,10048) and
                    ex.errno not in (errno.EACCES,errno.EADDRINUSE,errno.EPERM,10013,10048)):
                raise
            logging.warning('Porta %d indisponível (%s); tentando outra.',candidate,ex)
            continue
        PORT=server.server_address[1]
        threading.Thread(target=server.serve_forever,daemon=True).start()
        logging.info('HLS: http://localhost:%d/live.m3u8',PORT)
        return server
    raise SystemExit('Nenhuma porta HTTP pôde ser aberta. Confira se o Windows permite que o Python abra um servidor local. Não é necessário desativar o firewall.')

def ffmpeg_command(out, duration, generation):
    # Entrada de 1 quadro por segundo, saída H.264 a 5 FPS, sem espera em tempo real.
    return [FFMPEG or 'ffmpeg','-hide_banner','-loglevel','warning','-y',
            '-f','rawvideo','-pixel_format','rgb24','-video_size',f'{W}x{H}',
            '-framerate','1','-i','pipe:0','-f','lavfi','-i',
            'anullsrc=channel_layout=stereo:sample_rate=48000','-map','0:v','-map','1:a',
            '-vf','fps=5','-c:v','libx264','-preset','veryfast','-threads','2',
            '-pix_fmt','yuv420p','-crf','23','-maxrate','500k','-bufsize','1000k',
            '-g','30','-keyint_min','30','-sc_threshold','0','-c:a','aac','-b:a','32k',
            '-t',str(duration),'-f','hls','-hls_time','6','-hls_list_size','0',
            '-hls_playlist_type','vod','-hls_flags','independent_segments+temp_file',
            '-hls_segment_filename',str(out/f'seg_{generation}_%d.ts'),str(out/'live.m3u8')]


def cleanup_segments(active):
    # Mantém versões recentes para quem já iniciou a reprodução do vídeo anterior.
    cutoff=time.time()-RETENTION
    for p in OUT.glob('seg_*.ts'):
        if p.name in active: continue
        if not re.fullmatch(r'seg_(?:[0-9a-f]{24}_)?[0-9]+\.ts',p.name): continue
        try:
            if p.stat().st_mtime < cutoff: p.unlink()
        except OSError as ex: logging.warning('Não foi possível limpar %s: %s',p.name,ex)


def generate_vod(state):
    OUT.mkdir(parents=True,exist_ok=True)
    now=datetime.now(TZ)
    total=max(1,(sum(bool(g.get('channels')) for g in state['games'])+3)//4)
    duration=total*SLIDE
    generation=secrets.token_hex(12)
    logging.info('Gerando HLS VOD: %d páginas, %d segundos',total,duration)
    # Gera em pasta temporária e publica primeiro os segmentos e por último a playlist.
    # Se o FFmpeg falhar, a versão anterior continua disponível.
    with tempfile.TemporaryDirectory(prefix='.geracao_',dir=OUT) as tmp:
        stage=Path(tmp)
        proc=subprocess.Popen(ffmpeg_command(stage,duration,generation),stdin=subprocess.PIPE)
        try:
            for tick in range(duration):
                proc.stdin.write(render(state,now,tick).tobytes())
            proc.stdin.close()
            if proc.wait()!=0: raise RuntimeError('FFmpeg não conseguiu gerar o HLS.')
        finally:
            if proc.poll() is None:
                proc.kill(); proc.wait()
            if proc.stdin and not proc.stdin.closed:
                try: proc.stdin.close()
                except OSError: pass
        playlist=stage/'live.m3u8'
        text=playlist.read_text(encoding='utf-8')
        if '#EXT-X-ENDLIST' not in text or '#EXT-X-PLAYLIST-TYPE:VOD' not in text:
            raise RuntimeError('Playlist HLS incompleta ou não finita.')
        active={line.strip() for line in text.splitlines() if line.strip() and not line.startswith('#')}
        if not active or any(not re.fullmatch(rf'seg_{generation}_[0-9]+\.ts',n) or not (stage/n).is_file() for n in active):
            raise RuntimeError('Segmentos HLS ausentes ou inválidos.')
        # Remultiplexa todos os segmentos na ordem da playlist em um único MPEG-TS.
        # Copia vídeo e áudio sem recodificar: mesma programação e qualidade do HLS.
        full_ts=stage/'live.ts'
        subprocess.run([FFMPEG or 'ffmpeg','-hide_banner','-loglevel','error','-y',
                        '-i',str(playlist),'-map','0:v:0','-map','0:a:0',
                        '-c','copy','-f','mpegts',str(full_ts)],check=True)
        if not full_ts.is_file() or full_ts.stat().st_size==0:
            raise RuntimeError('FFmpeg não conseguiu gerar o MPEG-TS completo.')
        # Só publica depois que ambos os formatos foram gerados com sucesso.
        for name in active: os.replace(stage/name,OUT/name)
        os.replace(full_ts,OUT/'live.ts')
        os.replace(playlist,OUT/'live.m3u8')
    cleanup_segments(active)
    size=sum((OUT/n).stat().st_size for n in active)
    logging.info('HLS pronto: %.2f MB, %d segundos, %d segmentos',size/1_000_000,duration,len(active))
    logging.info('TS completo pronto: %.2f MB',(OUT/'live.ts').stat().st_size/1_000_000)
    return duration


# A assinatura contém somente dados exibidos (e URLs dos escudos), nunca a chave da API.
# O horário da consulta não entra na comparação; mudanças de data sempre renovam o vídeo.
STATE_FILE='programacao.json'

def fingerprint(day, games):
    fields=('id','home','away','league','time','status','channels','home_url','away_url','league_url')
    content={'schema':1,'date':day.isoformat(),'slide':SLIDE,'width':W,'height':H,
             'games':[{k:g.get(k) for k in fields} for g in games]}
    return hashlib.sha256(json.dumps(content,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')).hexdigest()


def read_signature(data):
    value=data.get('sha256') if isinstance(data,dict) else None
    return value if isinstance(value,str) and re.fullmatch(r'[a-f0-9]{64}',value) else None


def local_signature():
    try:
        playlist=(OUT/'live.m3u8').read_text(encoding='utf-8')
        names=[line.strip() for line in playlist.splitlines() if line.strip() and not line.startswith('#')]
        if '#EXT-X-ENDLIST' not in playlist or not names: return None
        if not all(re.fullmatch(r'seg_[a-f0-9]{24}_[0-9]+\.ts',n) and (OUT/n).stat().st_size>0 for n in names): return None
        if (OUT/'live.ts').stat().st_size<=0: return None
        return read_signature(json.loads((OUT/STATE_FILE).read_text(encoding='utf-8')))
    except (OSError,ValueError): return None


def published_signature():
    base=os.getenv('PUBLISHED_BASE_URL','').strip().rstrip('/')
    if not base: return None
    # A URL vem da configuração do GitHub Pages, nunca da API de jogos.
    if urlsplit(base).scheme!='https': raise RuntimeError('PUBLISHED_BASE_URL deve usar HTTPS.')
    try:
        response=requests.get(base+'/'+STATE_FILE,params={'v':secrets.token_hex(8)},
                              headers={'Cache-Control':'no-cache'},timeout=(5,15))
        if response.status_code==404: return None  # primeira publicação / migração
        response.raise_for_status()
        return read_signature(response.json())
    except (requests.RequestException,ValueError):
        # Em caso de falha temporária, gerar novamente é mais seguro do que omitir uma mudança.
        logging.warning('Não foi possível verificar a versão publicada; será gerada uma nova versão.')
        return None


def write_signature(signature, day):
    # Grava somente após os dois vídeos terem sido publicados localmente com sucesso.
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=OUT,delete=False) as f:
        tmp=Path(f.name)
        json.dump({'sha256':signature,'date':day.isoformat()},f)
    try: os.replace(tmp,OUT/STATE_FILE)
    finally: tmp.unlink(missing_ok=True)


def refresh_if_changed(initial=None, remote=False, force=False):
    day=datetime.now(TZ).date()
    payload=initial[1] if initial is not None and initial[0]==day else query(day)
    games=normalized_games(day,payload)
    signature=fingerprint(day,games)
    previous=published_signature() if remote else local_signature()
    if not force and previous==signature:
        logging.info('Programação sem mudanças: mantendo o vídeo anterior. FFmpeg não executado.')
        return False
    # Baixa escudos e inicia FFmpeg somente quando necessário.
    games,_,_=collect(day,payload,ordered=games)
    state={'day':day,'games':games,'updated':datetime.now(TZ),'notice':''}
    generate_vod(state)
    write_signature(signature,day)
    return True


def report_change(changed):
    path=os.getenv('GITHUB_OUTPUT')
    if path:
        with open(path,'a',encoding='utf-8') as f:
            f.write('changed='+('true' if changed else 'false')+'\n')


def run(once=False,force=False):
    if not FFMPEG or not (Path(FFMPEG).is_file() or shutil.which(FFMPEG)):
        raise SystemExit('FFmpeg não encontrado. Instale-o e adicione ao PATH (ou defina FFMPEG).')
    if not sys.stdin.isatty():
        if not API_INPUT: raise SystemExit('Configure APITO_FINAL_TOKEN ou APITO_FINAL_URL no ambiente.')
        require_token_noninteractive()
        day=datetime.now(TZ).date()
        try: initial=(day,query(day))
        except (APIError,ValueError) as ex: raise SystemExit(str(ex)) from None
    else:
        initial=validate_startup()
    OUT.mkdir(parents=True,exist_ok=True)
    if once:
        changed=refresh_if_changed(initial,remote=bool(os.getenv('PUBLISHED_BASE_URL')),force=force)
        report_change(changed)
        if changed:
            print(f'Playlist pronta: {OUT / "live.m3u8"}',flush=True)
            print(f'TS completo pronto: {OUT / "live.ts"}',flush=True)
            print('Publique live.ts, live.m3u8, programacao.json e os segmentos na mesma pasta.',flush=True)
        else:
            print('Sem mudanças: mantenha a publicação anterior.',flush=True)
        return
    configure_public()
    server=start_http()
    announced=False
    try:
        while True:
            started=time.monotonic()
            day=datetime.now(TZ).date()
            try:
                refresh_if_changed(initial,force=force and not announced)
                if not announced:
                    announce_links()
                    announced=True
            except Exception:
                logging.exception('Falha na atualização; mantendo o último vídeo publicado, se houver.')
            finally:
                initial=None
            deadline=started+INTERVAL
            logging.info('Aguardando a próxima consulta (até %d segundos).',INTERVAL)
            while time.monotonic()<deadline and datetime.now(TZ).date()==day:
                time.sleep(min(1,max(0,deadline-time.monotonic())))
    except KeyboardInterrupt: pass
    finally: server.shutdown(); server.server_close()


def require_token_noninteractive():
    global TOKEN
    try: TOKEN=parse_api_input(API_INPUT)
    except ValueError as ex: raise SystemExit(str(ex)) from None

if __name__=='__main__':
    print('CANAL TV BRASIL V14 | HLS VOD + MPEG-TS | 4 JOGOS POR TELA', flush=True)
    print('Arquivo em execucao: '+str(Path(__file__).resolve()), flush=True)
    if '--testar-porta' in sys.argv:
        OUT.mkdir(parents=True,exist_ok=True)
        server=start_http()
        print('Servidor HTTP funcionando. Pressione Ctrl+C para fechar.', flush=True)
        try:
            while True: time.sleep(1)
        except KeyboardInterrupt: pass
        finally: server.shutdown(); server.server_close()
    elif '--testar-api' in sys.argv:
        try:
            today,payload=validate_startup()
            games=sorted(normalize(payload,today),key=lambda g:g['time'])
        except Exception as ex:
            print(f'Falha na API: {ex}',file=sys.stderr)
            sys.exit(1)
        for g in games:
            print(f"{g['time']} | {g['home']} x {g['away']} | {g['league']} | TV: {', '.join(g['channels'])}")
        print(f'Total recebido: {len(payload)}; com canais brasileiros reconhecidos: {len(games)}')
    else: run(once='--gerar-uma-vez' in sys.argv,force='--forcar-geracao' in sys.argv)
