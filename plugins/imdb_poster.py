import re
import asyncio
import aiohttp
import warnings
import logging
from io import BytesIO
from datetime import datetime
from difflib import SequenceMatcher
from PIL import Image
from info import DREAMXBOTZ_IMAGE_FETCH, TMDB_API_KEY

logger = logging.getLogger(__name__)
Image.MAX_IMAGE_PIXELS = None
warnings.simplefilter("ignore", Image.DecompressionBombWarning)

TMDB_BEARER_TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiI2ZGU3YTIyZGU1YjE5YTFjNmUyZGU5ZWEyMzE2ZmQxMCIsIm5iZiI6MTc0NTMyMjQ2Mi41MzMsInN1YiI6IjY4MDc4MWRlYzVjODAzNWZiMDhhNjExNCIsInNjb3BlcyI6WyJhcGlfcmVhZCJdLCJ2ZXJzaW9uIjoxfQ.rMMJ2-PBIv8Y7ybxPIEpIlzTEXzuwrm9ruKxAUCAsbw'
TMDB_BASE_URL = 'https://api.themoviedb.org/3'
TMDB_IMAGE_BASE_URL = 'https://image.tmdb.org/t/p/original'
MIN_RUNTIME = 40

_session = None

async def get_session():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    return _session

async def fetch_image(url, size=(860, 1200)):
    if not DREAMXBOTZ_IMAGE_FETCH:
        return url
    try:
        session = await get_session()
        async with session.get(url) as response:
            if response.status != 200:
                return None
            data = await response.read()
            img = Image.open(BytesIO(data))
            img = img.resize(size, Image.LANCZOS)
            out = BytesIO()
            img.save(out, format="JPEG")
            out.seek(0)
            return out
    except Exception as e:
        logger.error(f"fetch_image error: {e}")
    return None

def _list_to_str_tmdb(data_list, limit=10, key=None):
    if not data_list or not isinstance(data_list, list):
        return None
    items = data_list[:limit]
    if key:
        return ", ".join(str(item.get(key, '')) for item in items if item)
    return ", ".join(str(item) for item in items if item)

def _extract_title_and_year(query: str):
    match = re.search(r'^(.*?)(?:\s+(\d{4}))?$', query.strip())
    if match:
        title, year_str = match.groups()
        year = int(year_str) if year_str and year_str.isdigit() else None
        return title.strip(), year
    return query.strip(), None

async def _tmdb_get(path, params=None, api_key=None):
    url = f"{TMDB_BASE_URL}/{path.lstrip('/')}"
    _params = params.copy() if params else {}
    _headers = {}
    if api_key:
        _params['api_key'] = api_key
    elif TMDB_BEARER_TOKEN:
        _headers = {'Authorization': f'Bearer {TMDB_BEARER_TOKEN}', 'Content-Type': 'application/json;charset=utf-8'}
    session = await get_session()
    async with session.get(url, params=_params, headers=_headers, ssl=False) as resp:
        resp.raise_for_status()
        return await resp.json()

async def _fetch_media_details(media_type: str, media_id: int, api_key=None):
    params = {'append_to_response': 'credits,external_ids,alternative_titles,release_dates,images'}
    return await _tmdb_get(f"{media_type}/{media_id}", params=params, api_key=api_key)

async def _search_media_id(query: str, api_key=None):
    title, year = _extract_title_and_year(query)
    multi_results = []
    words = title.split()
    queries_to_try = [title]
    if len(words) > 2:
        queries_to_try.extend([" ".join(words[:-1]), words[0]])
    elif len(words) == 2:
        queries_to_try.append(words[0])
    for target_query in list(dict.fromkeys(queries_to_try))[:3]:
        if not target_query:
            continue
        result = await _tmdb_get('search/multi', params={'query': target_query, 'language': 'en-US', 'page': 1, 'include_adult': 'false'}, api_key=api_key)
        multi_results = result.get('results', [])
        if multi_results:
            break

    def get_ratio(s1, s2):
        return SequenceMatcher(None, s1.lower(), s2.lower()).ratio() if s1 and s2 else 0

    scored_results = [(r, get_ratio(r.get('title') or r.get('name'), title)) for r in multi_results if get_ratio(r.get('title') or r.get('name'), title) >= 0.5]
    if not scored_results:
        scored_results = [(r, get_ratio(r.get('title') or r.get('name'), title)) for r in multi_results[:10]]

    today = datetime.utcnow().date()
    candidates_past, candidates_upcoming = [], []
    for r, ratio in scored_results:
        mtype = r.get('media_type')
        rd_str = r.get('release_date') or r.get('first_air_date')
        if not (rd_str and mtype in ['movie', 'tv']):
            continue
        try:
            rd_date = datetime.strptime(rd_str, '%Y-%m-%d').date()
        except ValueError:
            continue
        if year and abs(rd_date.year - year) > 1:
            continue
        if mtype == 'movie':
            try:
                details = await _fetch_media_details(mtype, r['id'], api_key=api_key)
                runtime = details.get('runtime')
                if details.get('video', False) or (runtime and runtime < MIN_RUNTIME):
                    continue
            except Exception:
                continue
        candidate = {'type': mtype, 'id': r['id'], 'date': rd_date, 'score': r.get('popularity', 0), 'ratio': ratio}
        (candidates_upcoming if rd_date > today else candidates_past).append(candidate)

    candidates_past.sort(key=lambda x: (x['ratio'], x['date'], x['score']), reverse=True)
    candidates_upcoming.sort(key=lambda x: (x['ratio'], x['date'], x['score']), reverse=True)
    final = candidates_past or candidates_upcoming
    return (final[0]['type'], final[0]['id']) if final else (None, None)

def _process_images(images_data):
    posters_by_lang, backdrops_by_lang = {}, {}
    for img in images_data.get('posters', []):
        lang = img.get('iso_639_1') or 'no_lang'
        posters_by_lang.setdefault(lang, []).append(f"{TMDB_IMAGE_BASE_URL}{img['file_path']}")
    for img in images_data.get('backdrops', []):
        lang = img.get('iso_639_1') or 'no_lang'
        backdrops_by_lang.setdefault(lang, []).append(f"{TMDB_IMAGE_BASE_URL}{img['file_path']}")
    return {'posters': posters_by_lang, 'backdrops': backdrops_by_lang}

async def _fetch_tmdb_data(query: str, api_key=None):
    media_type, media_id = await _search_media_id(query, api_key=api_key)
    if not media_id:
        return None
    details = await _fetch_media_details(media_type, media_id, api_key=api_key)
    images_structured = _process_images(details.get('images', {}))
    images_structured['original_language'] = details.get('original_language')
    return {
        'title': details.get('title') or details.get('name'),
        'localized_title': details.get('original_title') or details.get('original_name'),
        'year': (details.get('release_date') or details.get('first_air_date', ''))[:4],
        'rating': details.get('vote_average'),
        'genres': _list_to_str_tmdb(details.get('genres', []), key='name'),
        'poster_url': f"{TMDB_IMAGE_BASE_URL}{details.get('poster_path')}" if details.get('poster_path') else None,
        'url': f"https://www.themoviedb.org/{media_type}/{details.get('id')}",
        'images': images_structured,
    }

async def get_movie_details(query):
    from utils import get_poster
    data = await get_poster(query)
    if not data:
        return {}
    return {
        'title': data.get('title'),
        'year': data.get('year'),
        'genres': data.get('genres', 'N/A'),
        'rating': data.get('rating', 'N/A'),
        'poster_url': data.get('poster'),
        'url': data.get('url', '')
    }

async def get_movie_detailsx(query):
    q = str(query).strip()
    try:
        data = await _fetch_tmdb_data(q, api_key=TMDB_API_KEY or None)
        if not data:
            return await get_movie_details(q)
    except Exception as e:
        logger.info(f"TMDB failed, fallback to IMDb: {e}")
        return await get_movie_details(q)

    details = {
        'title': data.get('title') or data.get('localized_title'),
        'year': data.get('year') or None,
        'rating': round(float(data.get('rating', 0)), 1) if data.get('rating') is not None else None,
        'tmdb_url': data.get('url'),
    }
    raw = data.get('genres')
    details['genres'] = [s.strip() for s in raw.split(',')] if raw else []

    posters = data.get('images', {}).get('posters', {})
    orig_lang = data.get('images', {}).get('original_language')
    poster_url = data.get('poster_url')
    if not poster_url:
        for k in ('en', orig_lang, 'xx'):
            if k and posters.get(k):
                poster_url = posters[k][0]
                break
    details['poster_url'] = poster_url.replace("/original/", "/w1280/") if poster_url else None

    backdrops = data.get('images', {}).get('backdrops', {})
    backdrop_url = None
    for k in ('en', orig_lang, 'xx', 'no_lang'):
        if k and backdrops.get(k):
            backdrop_url = backdrops[k][0]
            break
    details['backdrop_url'] = backdrop_url.replace("/original/", "/w1280/") if backdrop_url else None
    return details
