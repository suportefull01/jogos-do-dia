"""Jogos do Dia V27. Fontes: FutebolNaTV e 365Scores exclusivamente.
Python 3.10+, requests, pillow, beautifulsoup4, tzdata, FFmpeg.
Use os dados e escudos apenas se tiver autorizacao para republica-los.
Endpoints publicos observados na captura; nao sao uma API com SLA.
"""
import argparse
import functools
import hashlib
import json
import math
import sys
import wave
from array import array
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps

W, H, FPS = 1280, 720, 5
TZ = ZoneInfo('America/Sao_Paulo')
OUT = Path(os.getenv('HLS_OUTPUT_DIR') or Path(__file__).resolve().parent / 'hls_tv_brasil').resolve()
STATE = 'programacao.json'
SEG_RE = re.compile(r'seg_[a-f0-9]{24}_[0-9]+\.ts')
TV_URL = 'https://www.futebolnatv.com.br/jogos-hoje'
TV_TOMORROW_URL = 'https://www.futebolnatv.com.br/jogos-amanha'
CACHE = Path(os.getenv('JOGOS_CACHE_FILE') or Path(__file__).resolve().parent / '.jogos-cache' / 'agenda.json').resolve()
PREPARED = Path(os.getenv('JOGOS_PREPARED_DIR') or CACHE.parent / 'prepared').resolve()
SOURCES = ('FutebolNaTV','365Scores')
SCORES_URL = 'https://webws.365scores.com/web/games/allscores/'
HEADERS = {'User-Agent':'JogosDoDia/18.0', 'Accept-Language':'pt-BR,pt;q=0.9'}
IMAGE_HOSTS = {'static.futebolnatv.com.br','imagecache.365scores.com'}


def log(msg): print(msg, flush=True)


def find_ffmpeg():
    for name in ('ffmpeg.exe','ffmpeg'):
        p = Path(__file__).resolve().parent / name
        if p.is_file(): return str(p)
    result = shutil.which('ffmpeg')
    if not result: raise RuntimeError('FFmpeg nao encontrado.')
    return result


def clean(s): return ' '.join(str(s or '').split())


def key(s):
    s = unicodedata.normalize('NFKD', clean(s).lower())
    return ' '.join(re.findall(r'[a-z0-9]+',''.join(c for c in s if not unicodedata.category(c).startswith('M'))))

# Equivalencias de nomes, sem similaridade aproximada. Nao se descartam
# cidade, numerais, United/City, categorias feminina ou de base.
TEAM_ALIASES = {key(alias):key(canonical) for canonical, aliases in [
    ('Bayern', ['Bayern de Munique','Bayern Munich','Bayern München','FC Bayern München','FC Bayern Munich']),
    ('Barcelona', ['FC Barcelona','Barcelona FC','Futbol Club Barcelona']),
    ('Celta Vigo', ['Celta de Vigo','RC Celta','RC Celta de Vigo','Real Club Celta de Vigo']),
    ('Braga', ['SC Braga','Sporting Clube de Braga']),
    ('Porto', ['FC Porto','Porto FC','Futebol Clube do Porto']),
    ('Roma', ['AS Roma','A S Roma']),
    ('West Ham', ['West Ham United','West Ham United FC']),
    ('Maritimo', ['CS Maritimo','CS Marítimo']),
    ('Palmeiras Sub-20', ['Palmeiras Junior','Palmeiras U20']),
    ('Atletico-MG Sub-20', ['Atletico-MG Junior','Atletico-MG U20']),
    ('Manchester United', ['Man United','Man Utd','Manchester Utd']),
    ('Manchester City', ['Man City','Manchester City FC']),
    ('PSG', ['Paris Saint-Germain','Paris Saint Germain','Paris SG']),
    ('Inter de Milão', ['Inter Milan','Internazionale','FC Internazionale Milano']),
    ('Sporting CP', ['Sporting Clube de Portugal','Sporting Lisbon','Sporting Lisboa']),
    ('Athletic Bilbao', ['Athletic Club Bilbao','Athletic de Bilbao']),
    ('Atletico-MG', ['Atlético Mineiro','Atletico Mineiro']),
    ('Athletico-PR', ['Athletico Paranaense','Athletico Curitiba']),
    ('Flamengo', ['CR Flamengo','Clube de Regatas do Flamengo']),
    ('Corinthians', ['SC Corinthians Paulista','Sport Club Corinthians Paulista']),
    ('Vasco da Gama', ['Vasco','CR Vasco da Gama']),
    ('Internacional', ['SC Internacional','Sport Club Internacional']),
] for alias in [canonical,*aliases]}
# Siglas de natureza juridica apenas nas extremidades. Excecoes onde a
# sigla distingue um clube real de outro (ex.: Barcelona do Equador).
CLUB_AFFIXES = {'fc','sc','ac','cf','cd','club','clube','futebol clube','football club','futbol club','club de futbol','clube de futebol'}
PROTECTED_TEAM_KEYS = {key(n) for n in ('Barcelona SC','SC Barcelona','FC United of Manchester','FC United','FC Porto','Porto FC')}
GENERIC_TEAM_KEYS = {'united','city','sporting','athletic','atletico','real','racing','sport','club','clube','deportivo','nacional'}
# Regras de campeonato espelhadas do Worker API V2.9 (worker.mjs).
# ALIASES_BASE define a lista original; ALIASES_EXTRA normaliza nomes,
# mas nao seleciona automaticamente todas as competicoes extras.
ALIASES_BASE = {'Brasileirão Série A': ['Campeonato Brasileiro',
                         'Campeonato Brasileiro Série A',
                         'Brasileirão',
                         'Brasileiro Série A',
                         'Brazil Serie A',
                         'Brazilian Serie A',
                         'Série A do Brasileirão',
                         'Brasileirão Betano',
                         'Brasileirão Série A Betano',
                         'Campeonato Brasileiro Série A Betano',
                         'Brasileiro'],
 'Brasileirão Série B': ['Campeonato Brasileiro Série B',
                         'Brasileiro Série B',
                         'Brazil Serie B',
                         'Brazilian Serie B',
                         'Série B do Brasileirão',
                         'Brasileirão Série B Superbet',
                         'Brasileirão Série B Betnacional'],
 'Brasileirão Série C': ['Campeonato Brasileiro Série C',
                         'Brasileiro Série C',
                         'Brazil Serie C',
                         'Brazilian Serie C',
                         'Série C do Brasileirão'],
 'Brasileirão Série D': ['Campeonato Brasileiro Série D',
                         'Brasileiro Série D',
                         'Brazil Serie D',
                         'Brazilian Serie D',
                         'Série D do Brasileirão'],
 'Brasileirão Feminino': ['Campeonato Brasileiro Feminino',
                          'Brasileirão Feminino Série A1',
                          'Brasileirão Feminino A1',
                          'Brasileiro Feminino A1',
                          'Brasileiro Feminino',
                          'Campeonato Brasileiro Feminino A1',
                          'Campeonato Brasileiro Feminino Série A1'],
 'Brasileirão Feminino A2': ['Brasileiro Feminino A2',
                             'Campeonato Brasileiro Feminino A2',
                             'Brasileirão Feminino Série A2'],
 'Brasileirão Feminino A3': ['Brasileiro Feminino A3',
                             'Campeonato Brasileiro Feminino A3',
                             'Brasileirão Feminino Série A3'],
 'Copa do Brasil': ['Brazil Cup'],
 'Copa do Brasil Sub-20': ['Copa do Brasil U20', 'Copa do Brasil Júnior', 'Copa do Brasil Sub 20'],
 'Libertadores': ['Copa Libertadores', 'Copa Libertadores da América', 'CONMEBOL Libertadores'],
 'Libertadores Feminina': ['Copa Libertadores Feminina',
                           'CONMEBOL Libertadores Feminina',
                           'Libertadores (F)',
                           'Copa Libertadores (F)'],
 'Sul-Americana': ['Copa Sul-Americana', 'Copa Sudamericana', 'CONMEBOL Sudamericana', 'CONMEBOL Sul-Americana'],
 'Champions League': ['UEFA Champions League', 'Liga dos Campeões', 'Liga dos Campeões da UEFA'],
 'Europa League': ['UEFA Europa League', 'Liga Europa', 'Liga Europa da UEFA'],
 'Conference League': ['UEFA Conference League',
                       'UEFA Europa Conference League',
                       'Europa Conference League',
                       'Liga Conferência',
                       'Liga Conferência da UEFA'],
 'Premier League': ['Campeonato Inglês',
                    'English Premier League',
                    'Inglaterra Premier League',
                    '1ª Divisão Inglesa'],
 'Campeonato Espanhol': ['La Liga',
                         'LaLiga',
                         'LaLiga EA Sports',
                         'La Liga EA Sports',
                         '1ª Divisão Espanhola',
                         'Primera División Espanha'],
 'Campeonato Italiano': ['Serie A Italiana',
                         'Serie A Itália',
                         'Italian Serie A',
                         'Serie A Enilive',
                         '1ª Divisão Italiana'],
 'Campeonato Alemão': ['Bundesliga',
                       'Bundesliga Alemã',
                       '1ª Divisão Alemã',
                       'German Bundesliga',
                       'Bundesliga Alemanha'],
 'Campeonato Francês': ['Ligue 1', 'Ligue 1 McDonalds', 'Ligue 1 McDonald’s', '1ª Divisão Francesa'],
 'Campeonato Português': ['Primeira Liga',
                          'Liga Portugal',
                          'Liga Portugal Betclic',
                          '1ª Divisão Portuguesa',
                          'Liga NOS'],
 'Copa da Inglaterra': ['FA Cup', 'English FA Cup'],
 'Copa da Liga Inglesa': ['EFL Cup', 'Carabao Cup', 'League Cup Inglaterra'],
 'Copa do Rei': ['Copa del Rey', 'Copa do Rei da Espanha', 'Copa da Espanha', 'Copa do Rei Espanha'],
 'Copa da Itália': ['Coppa Italia', 'Coppa Itália', 'Copa Italiana'],
 'Copa da Alemanha': ['DFB Pokal', 'DFB-Pokal', 'Copa Alemã'],
 'Copa da França': ['Coupe de France', 'Copa Francesa'],
 'Taça de Portugal': ['Copa de Portugal', 'Taça de Portugal Placard'],
 'Taça da Liga Portuguesa': ['Taça da Liga de Portugal', 'Copa da Liga Portuguesa', 'Taça da Liga'],
 'Copa do Mundo': ['Copa do Mundo FIFA', 'FIFA World Cup', 'Copa do Mundo Masculina', 'Mundial de Seleções'],
 'Copa do Mundo Feminina': ['Copa do Mundo (F)',
                            'Copa do Mundo FIFA Feminina',
                            'FIFA Women’s World Cup',
                            'FIFA Womens World Cup'],
 'Eurocopa': ['Euro', 'UEFA Euro', 'Campeonato Europeu de Seleções', 'Eurocopa UEFA'],
 'Eurocopa Feminina': ['Eurocopa (F)', 'UEFA Womens Euro', 'UEFA Women’s Euro'],
 'Copa América': ['Copa América CONMEBOL', 'CONMEBOL Copa América'],
 'Copa América Feminina': ['Copa América (F)', 'CONMEBOL Copa América Feminina'],
 'Mundial de Clubes': ['Copa do Mundo de Clubes',
                       'Copa do Mundo de Clubes FIFA',
                       'Mundial de Clubes FIFA',
                       'FIFA Club World Cup'],
 'Copa Intercontinental de Clubes': ['Copa Intercontinental FIFA',
                                     'Copa Intercontinental',
                                     'FIFA Intercontinental Cup']}

ALIASES_EXTRA = {'2ª Divisão Inglesa': ['Inglês 2ª Divisão', 'Inglaterra 2ª Divisão', 'EFL Championship', 'Championship Inglês'],
 '3ª Divisão Inglesa': ['Inglês 3ª Divisão', 'EFL League One'],
 '4ª Divisão Inglesa': ['Inglês 4ª Divisão', 'EFL League Two'],
 '5ª Divisão Inglesa': ['Inglês 5ª Divisão', 'National League Inglaterra'],
 '6ª Divisão Inglesa': ['Inglês 6ª Divisão'],
 'Liga dos Campeões da Ásia': ['AFC Champions League', 'AFC Champions League Elite', 'Liga dos Campeões AFC'],
 'Liga dos Campeões da Ásia 2': ['AFC Champions 2', 'AFC Champions League Two'],
 'Brasileirão Sub-17': ['Brasileiro Sub-17', 'Campeonato Brasileiro Sub-17'],
 'Brasileirão Sub-20': ['Brasileiro Sub-20', 'Campeonato Brasileiro Sub-20'],
 'Recopa Sul-Americana': ['Recopa Sudamericana', 'CONMEBOL Recopa'],
 'Copa do Mundo Sub-17': ['Mundial Sub-17',
                          'Mundial FIFA Sub-17',
                          'Copa do Mundo FIFA Sub-17',
                          'FIFA U-17 World Cup',
                          'Copa do Mundo U17'],
 'Copa do Mundo Sub-17 Feminina': ['Mundial Sub-17 (F)',
                                   'Mundial Sub-17 Feminino',
                                   'Mundial Sub-17 Feminina',
                                   'Copa do Mundo Sub-17 (F)',
                                   'Copa do Mundo Feminina Sub-17',
                                   'FIFA U-17 Women’s World Cup'],
 'Copa do Mundo Sub-20': ['Mundial Sub-20', 'Copa do Mundo FIFA Sub-20', 'FIFA U-20 World Cup'],
 'Copa do Mundo Sub-20 Feminina': ['Mundial Sub-20 (F)',
                                   'Copa do Mundo Sub-20 (F)',
                                   'Copa do Mundo Feminina Sub-20',
                                   'FIFA U-20 Women’s World Cup'],
 'Copa Intercontinental de Clubes': ['Copa Intercontinental da Fifa',
                                     'Copa Intercontinental da FIFA de Clubes',
                                     'FIFA Intercontinental Cup'],
 'Copa da Itália': ['Copa Itália', 'Copa Italia', 'Copa da Italia'],
 'Supercopa do Brasil': ['Supercopa Rei', 'Supercopa do Brasil Masculina', 'Super Copa do Brasil'],
 'Supercopa da Espanha': ['Super Copa da Espanha',
                          'Supercopa de España',
                          'Supertaça de Espanha',
                          'Spanish Super Cup'],
 'Supercopa da Inglaterra': ['Super Copa da Inglaterra',
                             'FA Community Shield',
                             'Community Shield',
                             'English Super Cup'],
 'Supercopa da Itália': ['Super Copa da Itália', 'Supercoppa Italiana', 'Italian Super Cup'],
 'Supercopa da Alemanha': ['Super Copa da Alemanha',
                           'DFL Supercup',
                           'DFL Super Cup',
                           'Franz Beckenbauer Supercup',
                           'Franz Beckenbauer Super Cup',
                           'German Super Cup'],
 'Supercopa da França': ['Super Copa da França',
                         'Trophée des Champions',
                         'Troféu dos Campeões',
                         'French Super Cup'],
 'Supercopa da UEFA': ['UEFA Super Cup', 'Supertaça da UEFA', 'Super Copa da UEFA'],
 'Campeonato Saudita': ['Liga Saudita', 'Saudi Pro League', 'Roshn Saudi League', 'Saudi Professional League'],
 'Campeonato Argentino': ['Liga Argentina',
                          'Primera División Argentina',
                          'Liga Profesional Argentina',
                          'Liga Profesional de Fútbol'],
 'Campeonato Holandês': ['Eredivisie', 'Liga Holandesa', 'Dutch Eredivisie'],
 'Campeonato Turco': ['Liga Turca', 'Süper Lig', 'Turkish Super Lig'],
 'MLS': ['Major League Soccer', 'Campeonato MLS'],
 'Campeonato Uruguaio': ['Campeonato Uruguaio - Cla',
                         'Campeonato Uruguaio - Clausura',
                         'Campeonato Uruguaio - Apertura',
                         'Campeonato Uruguaio Clausura',
                         'Campeonato Uruguaio Apertura',
                         'Primera División Uruguai',
                         'Liga Uruguaia'],
 'Amistosos Seleções': ['Amistosos de Seleções', 'Amistosos Internacionais de Seleções'],
 'World Cup Qualificação UEFA': ['World Cup Qualification UEFA',
                                 'FIFA World Cup Qualification UEFA',
                                 'Qualificação UEFA para a Copa do Mundo',
                                 'Eliminatórias Europeias da Copa do Mundo'],
 'UEFA Nations League': ['Liga das Nações da UEFA', 'Liga das Nações UEFA']}

PRIORITY_ONE_NAMES = ['Supercopa do Brasil',
 'Supercopa Rei',
 'Supercopa do Brasil Masculina',
 'Eliminatórias da Copa',
 'Recopa Sul-Americana',
 'Copa do Nordeste',
 'Futebol Olímpico',
 'Amistosos Seleções',
 'Amistosos de Seleções',
 'Amistosos Internacionais de Seleções',
 'Futebol Olímpico Feminino',
 'World Cup Qualificação UEFA',
 'World Cup Qualification UEFA',
 'FIFA World Cup Qualification UEFA',
 'Qualificação UEFA para a Copa do Mundo',
 'Supercopa da UEFA',
 'UEFA Super Cup',
 'Supertaça da UEFA',
 'UEFA Nations League',
 'Liga das Nações da UEFA',
 'Liga das Nações UEFA']

INTERNATIONAL_DEFAULT_NAMES = ['Campeonato Saudita',
 'Liga Saudita',
 'Saudi Pro League',
 'Roshn Saudi League',
 'Saudi Professional League',
 'Campeonato Argentino',
 'Liga Argentina',
 'Primera División Argentina',
 'Liga Profesional Argentina',
 'Liga Profesional de Fútbol',
 'Supercopa da Espanha',
 'Super Copa da Espanha',
 'Supercopa de España',
 'Supertaça de Espanha',
 'Spanish Super Cup',
 'Supercopa da Inglaterra',
 'Super Copa da Inglaterra',
 'FA Community Shield',
 'Community Shield',
 'English Super Cup',
 'Supercopa da Itália',
 'Super Copa da Itália',
 'Supercoppa Italiana',
 'Italian Super Cup',
 'Supercopa da Alemanha',
 'Super Copa da Alemanha',
 'DFL Supercup',
 'DFL Super Cup',
 'Franz Beckenbauer Supercup',
 'Franz Beckenbauer Super Cup',
 'German Super Cup',
 'Supercopa da França',
 'Super Copa da França',
 'Trophée des Champions',
 'Trofeu dos Campeões',
 'French Super Cup',
 'Campeonato Holandês',
 'Eredivisie',
 'Liga Holandesa',
 'Dutch Eredivisie',
 'Taça da Liga Portuguesa',
 'Taça da Liga de Portugal',
 'Copa da Liga Portuguesa',
 'Taça da Liga',
 'Campeonato Turco',
 'Liga Turca',
 'Süper Lig',
 'Turkish Super Lig',
 'MLS',
 'Major League Soccer',
 'Campeonato MLS',
 'Campeonato Uruguaio',
 'Campeonato Uruguaio - Cla',
 'Campeonato Uruguaio - Clausura',
 'Campeonato Uruguaio - Apertura',
 'Campeonato Uruguaio Clausura',
 'Campeonato Uruguaio Apertura',
 'Primera División Uruguai',
 'Liga Uruguaia']

STATE_NAMES = ['Acreano','Alagoano','Amapaense','Amazonense','Baiano','Brasiliense','Candango','Capixaba','Carioca','Catarinense','Cearense','Gaúcho','Goiano','Maranhense','Mato-Grossense','Sul-Mato-Grossense','Mineiro','Paraense','Paraibano','Paranaense','Paulista','Pernambucano','Piauiense','Potiguar','Rondoniense','Roraimense','Sergipano','Tocantinense']
LEAGUE_ALIASES = {key(alias):name for name,aliases in ALIASES_BASE.items() for alias in [name,*aliases]}
EXTRA_LEAGUE_ALIASES = {key(alias):name for name,aliases in ALIASES_EXTRA.items() for alias in [name,*aliases]}
STATE_KEYS = sorted({key(n) for n in STATE_NAMES},key=len,reverse=True)


def team_key(s):
    k=key(s)
    if k in TEAM_ALIASES: return TEAM_ALIASES[k]
    if k in PROTECTED_TEAM_KEYS: return k
    # Preserva sufixos de categoria (F, W, B, II, U20 etc.).
    # Retira somente siglas/palavras completas de clube, nunca do meio.
    original=k
    for affix in sorted(CLUB_AFFIXES,key=lambda a:(-len(a),a)):
        if k.startswith(affix+' '): k=k[len(affix)+1:]
        if k.endswith(' '+affix): k=k[:-len(affix)-1]
    if not k or k in GENERIC_TEAM_KEYS: return original
    return TEAM_ALIASES.get(k,k)


def league_name(s):
    s=clean(s)
    s=re.split(r'\s+[-–—]\s+(?:rodada|(?:primeira|segunda|terceira) rodada|final|semifinal|quartas|oitavas|fase|playoffs)\b',s,flags=re.I)[0]
    k=re.sub(r'\s+(?:19|20)\d{2}(?:\s+(?:19|20)?\d{2})?$','',key(s))
    alias=LEAGUE_ALIASES.get(k) or EXTRA_LEAGUE_ALIASES.get(k)
    if alias: return alias
    st=re.sub(r'^(?:campeonato|estadual) ','',k)
    for n in STATE_NAMES:
        nk=key(n)
        if st==nk or st.startswith(nk+' '):
            rest=st[len(nk):].strip()
            if not rest: return 'Campeonato '+n
            suffix=re.fullmatch(r'(?:serie )?([a-d]\d?)',rest)
            if suffix: return 'Campeonato '+n+' '+suffix[1].upper()
            break
    return s


def league_key(name):
    return re.sub(r'\s+(?:19|20)\d{2}(?:\s+(?:19|20)?\d{2})?$','',key(league_name(name)))


def preset_key(name):
    return re.sub(r'\bpaulistao\b','paulista',league_key(name))


def excluded_default(name):
    k=preset_key(name); state=re.sub(r'^(?:campeonato|estadual) ','',k)
    return bool(
        re.fullmatch(r'(?:(?:campeonato )?(?:brasileirao|brasileiro) (?:serie )?d|brazil(?:ian)? serie d|serie d do brasileirao)',k)
        or re.fullmatch(r'(?:paulista (?:serie )?a[23]|paulista (?:2|3) a? divisao|paulista (?:segunda|terceira) divisao|carioca (?:serie )?a2|carioca 2 a? divisao|carioca segunda divisao)',state)
        or re.fullmatch(r'(?:paulista|mineiro|pernambucano|carioca) (?:feminino|feminina|f)',state)
        or re.fullmatch(r'(?:feminino|feminina) (?:paulista|mineiro|pernambucano|carioca)',state)
        or re.fullmatch(r'(?:paulista (?:sub ?20|u ?20|junior|juniores)|(?:sub ?20|u ?20|junior|juniores) paulista)',state))


PRIORITY_ONE = {preset_key(n) for n in PRIORITY_ONE_NAMES}
INTERNATIONAL_DEFAULT = {preset_key(n) for n in INTERNATIONAL_DEFAULT_NAMES}


def added_default(name):
    k=preset_key(name)
    if k in PRIORITY_ONE or k in INTERNATIONAL_DEFAULT: return True
    qualifiers=(re.search(r'\beliminatorias?\b',k)
        and not re.search(r'\b(?:eurocopa|euro|copa america|copa africana|copa asiatica|olimpic[ao]s?|olimpiadas|nations league|liga das nacoes|mundial de clubes)\b',k)
        and (re.search(r'\b(?:copa(?: do mundo)?|mundial|world cup|sul americanas?|europeias?|africanas?|asiaticas?|oceania|concacaf|conmebol|uefa|caf|afc|ofc|america do sul|america do norte|america central|europa|africa|asia)\b',k) or re.fullmatch(r'eliminatorias?(?: fifa)?',k)))
    olympics=(not re.search(r'\bpre olimpic[ao]s?\b',k)
        and (re.search(r'\b(?:futebol olimpic[oa]s?|torneio olimpic[oa]s?|jogos olimpic[oa]s?|olimpiadas|olympic football|olympic games|olympics)\b',k) or re.search(r'\bfutebol\b.*\bolimpic[oa]s?\b',k)))
    return bool(qualifiers or olympics)


def original_green_league(name):
    k=key(league_name(name))
    if k in LEAGUE_ALIASES: return True
    state=re.sub(r'^(?:campeonato|estadual) ','',k)
    return any(state==n or re.fullmatch(re.escape(n)+r' (?:serie [a-d]\d?|[a-d]\d?|[1234] a? divisao|divisao (?:de acesso|especial)|segunda divisao|terceira divisao|feminino|sub ?\d{2})(?: (?:feminino|sub ?\d{2}))?',state) for n in STATE_KEYS)


def green_league(name):
    return not excluded_default(name) and (added_default(name) or original_green_league(name))


def green_brazil(g):
    k=key(league_name(g['league']))
    brazil=lambda n: bool(re.fullmatch(r'(?:selecao brasileira|brasil|brazil)(?: (?:f|w|feminino|feminina|masculino|olimpico|sub ?\d{2}|u\d{2}))*',key(n)))
    return bool(re.search(r'\b(?:amistosos?|eliminatorias|selecoes|nations league|liga das nacoes|torneio olimpico|olimpiadas|jogos olimpicos|sul americano|sulamericana|pre olimpico|copa do mundo|copa america|torneio internacional|finalissima|shebelieves cup|toulon)\b',k) and (brazil(g['home']) or brazil(g['away'])))


def read_green_history():
    # Guarda o equivalente ao videoDefault do Worker na agenda persistente,
    # sem alterar o arquivo YAML nem os caminhos usados pelo GitHub Actions.
    try:
        data=json.loads(CACHE.read_text(encoding='utf-8'))
        return {league_key(n) for n in data.get('green_brazil_v29',[]) if isinstance(n,str) and n}
    except (OSError,ValueError,AttributeError,TypeError): return set()


def approved_game(g, history=()):
    name=g['league']
    return not excluded_default(name) and (green_league(name) or green_brazil(g) or league_key(name) in history)


def filter_games(games):
    # API seleciona o campeonato inteiro ao identificar uma partida do Brasil.
    history=read_green_history() | {league_key(g['league']) for g in games if green_brazil(g) and g.get('channels') and not g.get('cancelled')}
    result=[{**g,'league':league_name(g['league'])} for g in games if g.get('channels') and approved_game(g,history)]
    excluded=sorted({g['league'] for g in games if not approved_game(g,history)},key=key)
    log(f'Filtro API V2.9: {len(result)} de {len(games)} partidas mantidas.')
    if excluded: log('Campeonatos fora da selecao: '+', '.join(excluded))
    return sorted(result,key=lambda g:(g['time'],key(g['league']),key(g['home']),key(g['away'])))


def channel_key(s):
    k=key(s)
    k=k.replace('ppv onefootball','onefootball')
    if k=='disney': return 'disney+'
    if k=='amazon prime video': return 'prime video'
    if k in ('youtube canal gol br','youtube canal golbrasil'): return 'youtube canal golbrasil'
    return k


def channels(items):
    result={}
    for s in items:
        s=clean(s)
        if not s or key(s) in ('a confirmar','sem transmissao','nao informado','nenhum','a definir'): continue
        result.setdefault(channel_key(s),s)
    return [result[k] for k in sorted(result)]


def image_url(u):
    if not isinstance(u,str): return ''
    p=urlparse(u)
    return u if p.scheme=='https' and p.hostname in IMAGE_HOSTS and not p.username and not p.password and p.port in (None,443) else ''


def crest365(t):
    try: ident=int(t['id']); version=int(t.get('imageVersion',1))
    except (KeyError, TypeError, ValueError): return ''
    if ident<=0 or version<0: return ''
    return f'https://imagecache.365scores.com/image/upload/f_png,w_82,h_82,c_limit,q_auto:eco,dpr_2,d_Competitors:default1.png/v{version}/Competitors/{ident}'


def is_cancelled(status):
    return bool(re.search(r'\b(?:cancelad[oa]s?|cancell?ed|adiad[oa]s?|postponed|suspens[oa]s?|suspended|abandonad[oa]s?|abandoned)\b',key(status)))


def parse_tv(html, day):
    soup=BeautifulSoup(html,'html.parser'); nodes=soup.select('article.match'); out=[]
    if not nodes:
        # Ausencia de artigos pode significar site alterado ou bloqueio. Nao publica vazio por engano.
        raise ValueError('Nenhum article.match encontrado; pagina vazia ou estrutura alterada.')
    for node in nodes:
        teams=node.select('.m-team'); league=node.select_one('.m-head b') or node.select_one('.m-head p')
        if len(teams)!=2 or not league: continue
        try: start=datetime.fromtimestamp(int(node['data-ts']),TZ)
        except (KeyError, ValueError, TypeError, OSError, OverflowError): continue
        if start.date()!=day: continue
        names=[]; images=[]
        for team in teams:
            name=team.select_one('.m-name'); img=team.select_one('img.m-crest')
            names.append(clean(name.get_text(' ',strip=True)) if name else '')
            images.append(image_url(urljoin(TV_URL,img.get('src',''))) if img else '')
        tv=channels([x.get_text(' ',strip=True) for x in node.select('.m-channels span')])
        cancelled=is_cancelled(node.get('data-status',''))
        if not all(names) or (not tv and not cancelled): continue
        out.append(dict(home=names[0],away=names[1],league=league_name(league.get_text(' ',strip=True)),time=start.strftime('%H:%M'),channels=tv,home_images=[images[0]] if images[0] else [],away_images=[images[1]] if images[1] else [],source='FutebolNaTV',cancelled=cancelled))
    if not out: raise ValueError('Nenhum jogo valido para o dia solicitado na pagina.')
    return out


def parse_365(data, day):
    if not isinstance(data,dict) or not isinstance(data.get('games'),list): raise ValueError('JSON sem lista games.')
    out=[]; dates=set()
    comps={str(c['id']):league_name(c['name']) for c in data.get('competitions',[]) if isinstance(c,dict) and c.get('sportId')==1 and c.get('id') is not None and clean(c.get('name'))}
    for g in data['games']:
        if not isinstance(g,dict): continue
        try:
            stamp=datetime.fromisoformat(g['startTime'].replace('Z','+00:00'))
            dates.add((stamp.astimezone(TZ) if stamp.tzinfo else stamp.replace(tzinfo=TZ)).date())
        except (KeyError,AttributeError,TypeError,ValueError): pass
    if data['games'] and day not in dates:
        raise ValueError('365Scores ainda nao retornou a data solicitada.')
    for g in data['games']:
        if not isinstance(g,dict) or g.get('sportId')!=1: continue
        h=g.get('homeCompetitor') or {}; a=g.get('awayCompetitor') or {}
        if not isinstance(h,dict) or not isinstance(a,dict): continue
        try: start=datetime.fromisoformat(g['startTime'].replace('Z','+00:00')); start=start.astimezone(TZ) if start.tzinfo else start.replace(tzinfo=TZ)
        except (KeyError,AttributeError,TypeError,ValueError): continue
        if start.date()!=day: continue
        names=[clean(h.get('name')),clean(a.get('name'))]
        tv=channels(re.split(r'\s*/\s*',clean(g.get('tvNetworkName'))))
        cancelled=is_cancelled(g.get('statusText')) or is_cancelled(g.get('shortStatusText'))
        if not all(names) or (not tv and not cancelled): continue
        out.append(dict(home=names[0],away=names[1],league=comps.get(str(g.get('competitionId'))) or league_name(g.get('competitionDisplayName')),time=start.strftime('%H:%M'),channels=tv,home_images=[u for u in [crest365(h)] if u],away_images=[u for u in [crest365(a)] if u],source='365Scores',cancelled=cancelled))
    return out


def get_source(name, day, tomorrow=False):
    with requests.Session() as s:
        if name=='FutebolNaTV':
            r=s.get(TV_TOMORROW_URL if tomorrow else TV_URL,headers={**HEADERS,'Accept':'text/html,application/xhtml+xml'},timeout=(8,25),allow_redirects=False)
        else:
            d=day.strftime('%d/%m/%Y')
            params={'appTypeId':5,'langId':31,'timezoneName':'America/Sao_Paulo','userCountryId':21,'startDate':d,'endDate':d,'withTop':'true','onlyOnTv':'true'}
            r=s.get(SCORES_URL,params=params,headers={**HEADERS,'Accept':'application/json'},timeout=(8,25),allow_redirects=False)
        log(f'{name} [{day}]: HTTP {r.status_code}')
        r.raise_for_status()
        if r.status_code!=200: raise ValueError('Resposta inesperada; nao seguindo redirecionamento.')
        return parse_tv(r.text,day) if name=='FutebolNaTV' else parse_365(r.json(),day)


def merge(*groups):
    # Cada grupo e uma fonte; a primeira tem prioridade de horario.
    # Agrupa por mandante, visitante e campeonato normalizados. A data
    # ja foi validada pela agenda, antes de entrar aqui.
    buckets={}
    for rows in groups:
        for raw in rows:
            g={**raw,'channels':list(raw['channels']),'home_images':list(raw['home_images']),'away_images':list(raw['away_images'])}
            buckets.setdefault(match_identity(g),{}).setdefault(g['source'],[]).append(g)

    def combine(p,g):
        if p['time']!=g['time']:
            log(f'Horario divergente: {p["home"]} x {p["away"]}; mantendo {p["time"]} da fonte prioritaria.')
        log(f'Duplicado unido: {p["home"]} x {p["away"]} / {g["home"]} x {g["away"]} ({p["time"]}, {p["league"]}).')
        p['channels']=channels(p['channels']+g['channels'])
        for side in ('home','away'):
            p[side+'_images']=list(dict.fromkeys(p[side+'_images']+g[side+'_images']))
            # Prefere nome compacto somente se a equivalencia ja foi confirmada.
            if len(g[side])<len(p[side]): p[side]=g[side]
        p['sources']=list(dict.fromkeys(p['sources']+g['sources']))
        return p

    games=[]
    for sources in buckets.values():
        unique=[]
        for source,rows in sources.items():
            by_time={}
            for g in rows:
                g['sources']=[g.pop('source')]
                if g['time'] in by_time: combine(by_time[g['time']],g)
                else: by_time[g['time']]=g
            unique.append(by_time)
        # Se cada fonte tem exatamente um confronto nessa competicao e data,
        # permite divergencia de horario (reagendamento), mantendo a prioridade.
        if len(unique)>1 and all(len(x)==1 for x in unique):
            p=next(iter(unique[0].values()))
            for rows in unique[1:]: combine(p,next(iter(rows.values())))
            games.append(p)
        else:
            # Se existe mais de um horario em alguma fonte, nao arrisca juntar
            # partidas distintas: exige horario identico.
            by_time={}
            for rows in unique:
                for hour,g in rows.items():
                    if hour in by_time: combine(by_time[hour],g)
                    else: by_time[hour]=g
            games.extend(by_time.values())
    return sorted(games,key=lambda g:(g['time'],key(g['league']),key(g['home']),key(g['away'])))


def read_agenda():
    try:
        data=json.loads(CACHE.read_text(encoding='utf-8'))
        return data['days'] if data.get('schema')==1 and isinstance(data.get('days'),dict) else {}
    except (OSError,ValueError,AttributeError,KeyError): return {}


def write_agenda(data, green_history=None):
    CACHE.parent.mkdir(parents=True,exist_ok=True)
    tmp=CACHE.with_suffix('.tmp')
    tmp.write_text(json.dumps({'schema':1,'days':data,'green_brazil_v29':sorted(read_green_history() if green_history is None else green_history)},ensure_ascii=False),encoding='utf-8')
    os.replace(tmp,CACHE)


def query_snapshot(name,day,tomorrow):
    try:
        rows=get_source(name,day,tomorrow)
        if len(rows)>300: raise ValueError('Limite de jogos excedido.')
        return rows
    except (requests.RequestException,ValueError,OSError,TypeError) as e:
        log(f'{name} [{day}] indisponivel: {type(e).__name__}: {e}')
        return None


def match_identity(g):
    return (team_key(g['home']),team_key(g['away']),league_key(g['league']))


def combined_agenda(cache, day, fresh=()):
    entries=cache.get(str(day),{})
    order=sorted(SOURCES,key=lambda n:n not in fresh)
    groups=[entries[n]['games'] for n in order if n in entries]
    if not groups:
        raise RuntimeError(f'Nenhuma programacao valida para {day}, nem guardada.')
    # Cancelamento explicito confirmado hoje vence uma previa antiga. Uma
    # previa cancelada nao vence uma partida reativada em resposta atual.
    # Protege confrontos distintos entre os mesmos times em horarios diferentes.
    all_rows=[g for rows in groups for g in rows]
    seen_times={}
    for g in all_rows:
        seen_times.setdefault((g['source'],match_identity(g)),set()).add(g['time'])
    ambiguous={identity for (_,identity),hours in seen_times.items() if len(hours)>1}
    def cancel_key(g):
        identity=match_identity(g)
        return (identity,g['time'] if identity in ambiguous else None)
    current_active={cancel_key(g) for n in fresh if n in entries for g in entries[n]['games'] if not g.get('cancelled')}
    cancelled={cancel_key(g) for n in order if n in entries for g in entries[n]['games']
               if g.get('cancelled') and (n in fresh or cancel_key(g) not in current_active)}
    games=merge(*[[g for g in rows if not g.get('cancelled') and cancel_key(g) not in cancelled] for rows in groups])
    if not games and len(groups)<2 and not any(groups):
        raise RuntimeError('Fonte restante vazia; publicacao anterior preservada.')
    if len(games)>300: raise ValueError('Mais de 300 jogos; verificacao necessaria.')
    log(f'Programacao combinada [{day}]: {len(games)} jogos; cancelamentos/adiamentos identificados: {len(cancelled)}.')
    return games


def fetch_games(day):
    # O cache e separado por data e fonte; nao mistura ontem com hoje.
    # Consulta hoje e amanha em paralelo, sem depender da troca de aba do site.
    tomorrow=day+timedelta(days=1)
    cache=read_agenda()
    green_history=read_green_history()
    # Inclui competicoes de selecao identificadas em dias anteriormente guardados.
    for old_day in cache:
        try:
            green_history.update(league_key(g['league']) for g in combined_agenda(cache,old_day) if green_brazil(g) and g.get('channels'))
        except (RuntimeError,ValueError): pass
    cache={str(d): cache.get(str(d),{}) for d in (day,tomorrow)}
    jobs=[(name,d,d==tomorrow) for d in (day,tomorrow) for name in SOURCES]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda job:query_snapshot(*job),jobs))
    fresh_today=set()
    for (name,d,is_tomorrow),rows in zip(jobs,results):
        old=cache[str(d)].get(name)
        # Resposta vazia sem confirmacao suficiente nao apaga uma agenda conhecida.
        # Se houver jogos validos na resposta, substitui a lista inteira (inclusive remocoes).
        if rows is not None and (rows or not (old and old.get('games'))):
            kind='previa' if is_tomorrow else 'hoje'
            if not old or old.get('games')!=rows or old.get('kind')!=kind:
                cache[str(d)][name]={'games':rows,'kind':kind,'saved_at':datetime.now(TZ).isoformat()}
            if not is_tomorrow: fresh_today.add(name)
            log(f'{name} [{d}]: {len(rows)} jogos guardados ({"amanha" if is_tomorrow else "hoje"}).')
        elif old is not None:
            log(f'{name} [{d}]: mantendo {len(old["games"])} jogos guardados ({old["kind"]}).')
    # Salva mesmo quando o video nao muda, ou quando nao ha dados para hoje.
    for d in (day,tomorrow):
        try:
            green_history.update(league_key(g['league']) for g in combined_agenda(cache,d,fresh_today if d==day else ()) if green_brazil(g) and g.get('channels'))
        except (RuntimeError,ValueError): pass
    write_agenda(cache,green_history)
    return combined_agenda(cache,day,fresh_today)


@functools.lru_cache(maxsize=32)
def font(size,bold=False):
    names=['DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf',str(Path(os.environ.get('WINDIR','C:/Windows'))/'Fonts'/('arialbd.ttf' if bold else 'arial.ttf'))]
    for n in names:
        try: return ImageFont.truetype(n,size)
        except OSError: pass
    return ImageFont.load_default()


def fit(d,s,width,size,min_size=13,bold=True):
    for n in range(size,min_size-1,-1):
        f=font(n,bold)
        if d.textlength(s,font=f)<=width: return s,f
    f=font(min_size,bold)
    while s and d.textlength(s+'…',font=f)>width: s=s[:-1]
    return s+'…',f


def center(d,s,x,y,width,size,color='white',minimum=13):
    s,f=fit(d,s,width,size,minimum); d.text((x,y),s,font=f,fill=color,anchor='mm')


@functools.lru_cache(maxsize=1)
def background():
    im=Image.new('RGB',(W,H)); d=ImageDraw.Draw(im)
    for y in range(H):
        t=y/H; d.line((0,y,W,y),fill=(int(8+8*t),int(18+15*t),int(32+16*t)))
    glow=Image.new('RGB',(W,H)); gd=ImageDraw.Draw(glow)
    gd.ellipse((-260,-240,590,480),fill=(8,51,74)); gd.ellipse((800,180,1500,900),fill=(5,51,41))
    from PIL import ImageChops
    im=ImageChops.add(im,glow.filter(ImageFilter.GaussianBlur(100)))
    d=ImageDraw.Draw(im)
    for x in range(-600,1500,160): d.line((x,720,x+720,0),fill='#193449',width=1)
    return im


def get_logo(url):
    if not image_url(url): return None
    try:
        with requests.get(url,headers={**HEADERS,'Accept':'image/png,image/*;q=0.8'},timeout=(5,12),stream=True,allow_redirects=False) as r:
            if r.status_code!=200 or not r.headers.get('Content-Type','').lower().startswith('image/'): return None
            data=bytearray()
            for chunk in r.iter_content(65536):
                data.extend(chunk)
                if len(data)>3_000_000: return None
        with Image.open(BytesIO(data)) as img:
            if img.width*img.height>4_000_000: return None
            im=ImageOps.exif_transpose(img).convert('RGBA'); im.thumbnail((110,110),Image.Resampling.LANCZOS); return im
    except (requests.RequestException,OSError,ValueError): return None


def logo(im,d,urls,logos,name,cx,cy):
    pic=next((logos.get(u) for u in urls if logos.get(u) is not None),None)
    if pic is not None:
        p=pic.copy(); p.thumbnail((92,92),Image.Resampling.LANCZOS); im.paste(p,(cx-p.width//2,cy-p.height//2),p)
    else:
        initials=''.join(x[0].upper() for x in name.split() if x and x[0].isalnum())[:3]
        center(d,initials,cx,cy,92,28,'#d7edf6',13)


def card(im,d,g,x,y,logos):
    w,h=580,230
    d.rounded_rectangle((x+3,y+5,x+w+3,y+h+5),radius=20,fill='#08111c')
    d.rounded_rectangle((x,y,x+w,y+h),radius=20,fill='#142f43',outline='#32586a',width=2)
    d.rounded_rectangle((x+10,y+10,x+w-10,y+38),radius=9,fill='#1c3d50')
    center(d,g['league'].upper(),x+w//2,y+24,w-44,17,'#b8e3ef')
    for side,cx in [('home',x+128),('away',x+w-128)]:
        logo(im,d,g[side+'_images'],logos,g[side],cx,y+90)
        center(d,g[side],cx,y+151,240,23,'white',13)
    center(d,'×',x+w//2,y+76,80,24,'#9fb9ca')
    center(d,g['time'],x+w//2,y+112,112,33,'#73f2bf')
    d.rounded_rectangle((x+12,y+171,x+w-12,y+218),radius=11,fill='#091d2c')
    # Divide canais em duas linhas quando necessario; nao separa o nome no meio.
    text=' / '.join(g['channels']); f=font(19,True)
    if d.textlength(text,font=f)<=w-38: center(d,text,x+w//2,y+195,w-38,19,'#a4e9fa')
    else:
        options=[(' / '.join(g['channels'][:i]),' / '.join(g['channels'][i:])) for i in range(1,len(g['channels']))]
        if options:
            a,b=min(options,key=lambda p:max(d.textlength(p[0],font=f),d.textlength(p[1],font=f)))
            center(d,a,x+w//2,y+185,w-38,16,'#a4e9fa',11); center(d,b,x+w//2,y+204,w-38,16,'#a4e9fa',11)
        else: center(d,text,x+w//2,y+195,w-38,19,'#a4e9fa',11)


def pages_for(games):
    rows=sorted(games,key=lambda g:(g['time'],key(g['league']),key(g['home']),key(g['away'])))
    count=(len(rows)+3)//4
    return [('ORDEM DE HORÁRIO',rows[i:i+4],i//4+1,count) for i in range(0,len(rows),4)] or [('PROGRAMAÇÃO',[],1,1)]


def render(day,page,index,total,logos):
    league,rows,lp,lt=page; im=background().copy(); d=ImageDraw.Draw(im)
    d.rectangle((0,0,W,6),fill='#6deeb5')
    d.text((44,25),'JOGOS DO DIA',font=font(43,True),fill='white')
    d.text((47,78),'FUTEBOL  •  GUIA DE TRANSMISSÕES',font=font(18,True),fill='#9cc3d3')
    d.text((1236,35),day.strftime('%d/%m/%Y'),font=font(27,True),fill='#e5f6fa',anchor='ra')
    d.text((1236,75),'HORÁRIO DE BRASÍLIA',font=font(16,True),fill='#9cc3d3',anchor='ra')
    d.rounded_rectangle((44,112,1236,158),radius=12,fill='#1a4554')
    t,f=fit(d,league.upper(),1000,26); d.text((62,135),t,font=f,fill='#d9fff2',anchor='lm')
    d.text((1218,135),f'{lp}/{lt}',font=font(19,True),fill='#b2e4dc',anchor='rm')
    for i,g in enumerate(rows):
        if len(rows)==1: x,y=350,294
        elif len(rows)==2: x,y=46+(i%2)*608,300
        elif len(rows)==3 and i==2: x,y=350,416
        else: x,y=46+(i%2)*608,174+(i//2)*242
        card(im,d,g,x,y,logos)
    if not rows: center(d,'SEM JOGOS NOS CAMPEONATOS SELECIONADOS',640,380,1150,34,'#cdebf1')
    d.text((1234,672),f'{index:02d} / {total:02d}',font=font(19,True),fill='#a8e5d7',anchor='ra')
    d.rounded_rectangle((46,700,1234,707),radius=3,fill='#264659')
    d.rounded_rectangle((46,700,46+max(6,int(1188*index/total)),707),radius=3,fill='#6deeb5')
    return im


def demo_games():
    out=[]
    for league,home,away,hour in [('Brasileirão Série A','Equipe Azul','Equipe Verde','20:00'),('Campeonato Espanhol','Equipe Norte','Equipe Sul','16:30'),('Champions League','Equipe Leste','Equipe Oeste','19:00'),('Copa do Brasil Sub-20','Equipe Um','Equipe Dois','21:30'),('5ª Divisão Inglesa','Equipe Três','Equipe Quatro','14:00')]:
        out.append(dict(home=home,away=away,league=league,time=hour,channels=['Canal de teste','Streaming de teste'],home_images=[],away_images=[],sources=['demo']))
    return out


def collect(stage,args,day=None,games=None):
    day=day or datetime.now(TZ).date()
    if games is None: games=demo_games() if args.demo else fetch_games(day)
    games=filter_games(games)
    urls=sorted({u for g in games for side in ('home','away') for u in g[side+'_images']})
    with ThreadPoolExecutor(max_workers=6) as pool: logos=dict(zip(urls,pool.map(get_logo,urls)))
    pages=pages_for(games); paths=[]; digest=hashlib.sha256()
    digest.update(json.dumps({'schema':'v27-lista-api-v29','day':str(day),'fps':FPS,'seconds':args.segundos,'segment':args.segmento,'demo':args.demo},sort_keys=True).encode())
    for i,page in enumerate(pages,1):
        im=render(day,page,i,len(pages),logos); digest.update(im.tobytes())
        p=stage/f'frame_{i:03d}.png'; im.save(p,compress_level=1); paths.append(p)
    return paths,digest.hexdigest(),day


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


def published_metadata():
    base = os.getenv('PUBLISHED_BASE_URL','').strip().rstrip('/')
    if not base:
        try: return json.loads((OUT/STATE).read_text(encoding='utf-8')) if local_signature() else {}
        except (OSError,ValueError): return {}
    if urlparse(base).scheme != 'https': raise ValueError('PUBLISHED_BASE_URL deve usar HTTPS.')
    try:
        with requests.get(base+'/'+STATE, params={'v':secrets.token_hex(8)}, headers={'Cache-Control':'no-cache'}, timeout=(5,15)) as r:
            if r.status_code == 404: return {}
            r.raise_for_status()
            data=r.json()
            if not isinstance(data,dict) or not read_signature(data): return None
            return data
    except (requests.RequestException, ValueError):
        log('Nao foi possivel consultar a publicacao; consultando fontes normalmente.')
        return None


def prepared_metadata(day,args):
    try:
        meta=json.loads((PREPARED/STATE).read_text(encoding='utf-8'))
        if (meta.get('date')!=str(day) or meta.get('settings')!=video_settings(args) or not read_signature(meta)):
            return None
        names=segments((PREPARED/'live.m3u8').read_text(encoding='utf-8'))
        if not all((PREPARED/n).is_file() and (PREPARED/n).stat().st_size>0 for n in [*names,'live.ts']): return None
        return meta
    except (OSError,ValueError,AttributeError,TypeError): return None


def video_settings(args):
    return {'schema':'v27-lista-api-v29','seconds':args.segundos,'segment':args.segmento,'fps':FPS,'demo':args.demo}


def publish_prepared(day,args):
    meta=prepared_metadata(day,args)
    if not meta: return False
    # Copia apenas os arquivos referenciados, preservando o preparado para
    # nova tentativa se o deploy falhar. A playlist e a assinatura vao por ultimo.
    names=segments((PREPARED/'live.m3u8').read_text(encoding='utf-8'))
    with tempfile.TemporaryDirectory(prefix='.publicar_',dir=OUT.parent) as tmp:
        stage=Path(tmp)
        for name in [*names,'live.ts','live.m3u8',STATE]: shutil.copyfile(PREPARED/name,stage/name)
        if datetime.now(TZ).date()!=day: raise RuntimeError('Data mudou durante a publicacao.')
        for name in [*names,'live.ts','live.m3u8',STATE]: os.replace(stage/name,OUT/name)
    log(f'Video de {day} ja preparado: publicando sem consultar fontes ou executar FFmpeg.')
    return True


def prepare_tomorrow(args):
    today=datetime.now(TZ).date(); day=today+timedelta(days=1)
    # A consulta regular anterior guarda a agenda mesmo sem gerar video.
    games=demo_games() if args.demo else combined_agenda(read_agenda(),day)
    PREPARED.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.preparar_',dir=PREPARED.parent) as tmp:
        stage=Path(tmp)
        paths,signature,_=collect(stage,args,day,games)
        previous=prepared_metadata(day,args)
        if not args.forcar_geracao and previous and previous['sha256']==signature:
            log('Video de amanha ja preparado e sem mudancas.'); return False
        names,duration=generate(find_ffmpeg(),stage,paths,args)
        if datetime.now(TZ).date()!=today: raise RuntimeError('Virada durante a preparacao; usar agenda guardada.')
        (stage/STATE).write_text(json.dumps({'sha256':signature,'telas':len(paths),'duration':duration,'date':str(day),'settings':video_settings(args)}),encoding='utf-8')
        # Somente os arquivos finais entram no armazenamento persistente.
        fresh=stage/'final'; fresh.mkdir()
        for name in [*names,'live.ts','live.m3u8',STATE]: os.replace(stage/name,fresh/name)
        backup=stage/'anterior'
        if PREPARED.exists(): os.replace(PREPARED,backup)
        try: os.replace(fresh,PREPARED)
        except OSError:
            if backup.exists(): os.replace(backup,PREPARED)
            raise
    log(f'Video de amanha ({day}) preparado: {duration}s. Ainda nao publicado.')
    return True


def create_music(path, seconds):
    """Trilha instrumental original ciclica, gerada localmente, sem arquivos externos.
    Quatro compassos por tela (80 BPM com 12 segundos), PCM stereo 48 kHz.
    As caudas das notas atravessam a fronteira do ciclo por indices circulares.
    """
    rate = 48000
    n = int(seconds * rate)
    beat = seconds / 16.0
    left = array('f', [0.0]) * n
    right = array('f', [0.0]) * n
    tau = 2 * math.pi
    sin, exp = math.sin, math.exp

    def note(midi, start, length, gain, pan=0.0, kind='pad'):
        f = 440.0 * 2 ** ((midi - 69) / 12.0)
        count = max(2, round(length * rate))
        offset = round(start * rate)
        attack = min(0.16 if kind == 'pad' else 0.026, length * 0.22)
        release = min(0.35 if kind == 'pad' else 0.16, length * 0.35)
        lg = gain * math.sqrt((1-pan)/2)
        rg = gain * math.sqrt((1+pan)/2)
        w = tau*f/rate
        for i in range(count):
            t = i/rate
            a = min(1.0, t/attack, max(0.0, (count-1-i)/(rate*release)))
            env = a*a*(3-2*a)
            x = w*i
            if kind == 'pad':
                v = (sin(x)+0.17*sin(2*x)+0.045*sin(3*x))*env
            elif kind == 'bass':
                v = (sin(x)+0.10*sin(2*x))*env*exp(-1.1*t)
            else:
                v = (sin(x)+0.22*sin(2*x)*exp(-5*t)+0.07*sin(3*x)*exp(-8*t))*env*exp(-2.8*t)
            j = (offset+i) % n
            left[j] += v*lg
            right[j] += v*rg

    # Harmonia e frase instrumental originais, sem reproduzir nenhuma faixa existente.
    chords = [(50,57,61,66), (45,57,59,64), (47,54,62,66), (43,55,57,62)]
    melody = [(69,66,64,69),(71,69,64,66),(66,69,74,71),(69,67,62,64)]
    for bar, chord in enumerate(chords):
        start = bar*4*beat
        for k, midi in enumerate(chord[1:]):
            note(midi, start-0.12*beat, 4.24*beat, 0.065, (-0.55,0.15,0.55)[k])
        for b in (0,2):
            note(chord[0]-12, start+b*beat, 1.65*beat, 0.12, kind='bass')
        for k, b in enumerate((0.5,1.5,2.75,3.5)):
            note(melody[bar][k], start+b*beat, 1.0*beat, 0.055, (-0.28,0.28)[k%2], 'pluck')
        # Pulso suave e grave, sem caixa ou pratos agressivos.
        for b in (0,2):
            note(37, start+b*beat, 0.32*beat, 0.025, kind='bass')

    # Volume discreto: RMS alvo -29 dBFS e margem de pico de -18 dBFS.
    rms = math.sqrt(sum(v*v for v in left)+sum(v*v for v in right))/math.sqrt(2*n)
    peak = max(max(map(abs,left)),max(map(abs,right)))
    gain = min(10**(-29/20)/max(rms,1e-12),10**(-18/20)/max(peak,1e-12))
    pcm = array('h')
    for l,r in zip(left,right):
        pcm.extend((round(l*gain*32767),round(r*gain*32767)))
    if sys.byteorder != 'little': pcm.byteswap()
    with wave.open(str(path),'wb') as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(pcm.tobytes())
    return path


def generate(ffmpeg, stage, paths, args):
    duration = len(paths)*args.segundos
    generation = secrets.token_hex(12)
    gop = args.segmento*FPS
    playlist = stage/'live.m3u8'
    music = create_music(stage/'trilha_original.wav', args.segundos)
    cmd = [ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-y',
           '-f','rawvideo','-pix_fmt','rgb24','-video_size',f'{W}x{H}','-framerate','1','-i','pipe:0',
           '-stream_loop','-1','-i',str(music),
           '-map','0:v','-map','1:a','-vf',f'fps={FPS}','-c:v','libx264','-preset','veryfast','-threads','2',
           '-pix_fmt','yuv420p','-crf','23','-maxrate','500k','-bufsize','1000k',
           '-g',str(gop),'-keyint_min',str(gop),'-sc_threshold','0','-c:a','aac','-b:a','64k','-ar','48000',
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
    day=datetime.now(TZ).date()
    published=published_metadata() if args.gerar_uma_vez else None
    if (args.gerar_uma_vez and not args.forcar_geracao and published is not None
            and published.get('date')!=str(day) and publish_prepared(day,args)):
        return True
    # Pasta temporaria no mesmo volume, mas fora do diretorio publico.
    with tempfile.TemporaryDirectory(prefix='.jogos_',dir=OUT.parent) as tmp:
        stage=Path(tmp)
        paths, signature, day=collect(stage,args)
        previous=read_signature(published) if args.gerar_uma_vez else local_signature()
        if not args.forcar_geracao and previous==signature:
            log('Programacao sem mudancas. Mantendo o video anterior; FFmpeg nao executado.')
            return False
        names,duration=generate(find_ffmpeg(),stage,paths,args)
        if datetime.now(TZ).date()!=day: raise RuntimeError('Data mudou durante a geracao; nova execucao necessaria.')
        (stage/STATE).write_text(json.dumps({'sha256':signature,'telas':len(paths),'duration':duration,'date':day.isoformat()}),encoding='utf-8')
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
    ap=argparse.ArgumentParser(description='Jogos do Dia V27: jogos selecionados por horario em HLS VOD e MPEG-TS')
    ap.add_argument('--host',default='127.0.0.1')
    ap.add_argument('--porta',type=int,default=8095)
    ap.add_argument('--segundos',type=int,default=12)
    ap.add_argument('--atualizar',type=int,default=3600)
    ap.add_argument('--segmento',type=int,default=6)
    ap.add_argument('--demo',action='store_true')
    ap.add_argument('--gerar-uma-vez',action='store_true')
    ap.add_argument('--forcar-geracao',action='store_true')
    ap.add_argument('--preparar-amanha',action='store_true',help='Prepara o video de amanha sem publicar')
    a=ap.parse_args()
    if min(a.segundos,a.atualizar,a.segmento)<1 or not 1<=a.porta<=65535:
        ap.error('Valores de tempo e porta invalidos.')
    log('JOGOS DO DIA V27 | FUTEBOLNATV + 365SCORES | HLS VOD + MPEG-TS | TRILHA ORIGINAL | SEM TOKEN')
    if a.preparar_amanha:
        try: prepare_tomorrow(a)
        except (requests.RequestException,ValueError,OSError,RuntimeError,subprocess.SubprocessError) as e:
            log(f'Falha ao preparar amanha: {type(e).__name__}: {e}'); return 1
        return 0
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
