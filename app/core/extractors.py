import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.models.responses import WebResponse, BehaviorHints, Subtitle
from app.core.multithreading import MultiThreading
from typing import List, Callable, Any, Optional, Iterator, Tuple
from app.core.logger import Logger
import logging
from app.sources.general import \
    vidking as vidking, \
    vidsrc as vidsrc, \
    vidnest as vidnest_general, movy as movy, \
    aether as aether, \
    cinejoy as cinejoy, \
    vsembed as vsembed, \
    showbox as showbox, \
    sevenmovies as sevenmovies, \
    atlantic as atlantic
from app.sources.general import *
from app.sources.anime import miruro as miruro, vidnest as vidnest, four_animo as four_animo, \
    yomi as yomi, anikoto as anikoto
from app.sources.regional import tamilblasters as tamilblasters, moviesda as moviesda, tamilmv as tamilmv
from app.core.caching import TmdbCache, WebCache
from app.config import LOCAL_URL, TUNNEL_URL, USE_CACHE_UPTO
from app.core.subtitles import Subtitles
from app.external.tmdb import Tmdb
from app.external.anilist import AniBridgeV3Resolver
from app.external.opensubtitles import OpenSubtitles
from requests.exceptions import RequestException


# General Scrapers
vidking_scraper = vidking.VidkingScraper()
vidsrc_scraper = vidsrc.VidsrcScraper()
vidnest_general_scraper = vidnest_general.VidnestScraper()
movy_scraper = movy.MovyScraper()
cinejoy_scraper = cinejoy.Cinejoy()
vsembed_scraper = vsembed.Vsembed()
showbox_scraper = showbox.Showbox()
sevenmovies_scraper = sevenmovies.SevenMovies()
atlantic_scraper = atlantic.Atlantic()

# Aether
subtitulado = aether.Subtitulado()
lul = aether.Lul()
link = aether.Link()
meridian = aether.Meridian()

# Anime Scrapers
four_animo_scraper = four_animo.FourAnimoScraper()
miruro_scraper = miruro.MiruroScraper()
vidnest_scraper = vidnest.VidnestScraper()
yomi_scraper = yomi.YomiScraper()
anikoto_scraper = anikoto.AnikotoScraper()

# Regional Scrapers
tamilblasters_scraper = tamilblasters.TamilBlasters()
moviesda_scraper = moviesda.Moviesda()
tamilmv_scraper = tamilmv.TamilMv()

# Other
anibride = AniBridgeV3Resolver()
if not TUNNEL_URL == LOCAL_URL: anibride.load_database()  # Load AniBridge database only if TUNNEL_URL is not equal to LOCAL_URL
open_subtitles = OpenSubtitles()


class StreamExtractor:
    web_cache = WebCache()
    tmdb_cache = TmdbCache()
    tmdb_client = Tmdb(tmdb_cache)
    logger = Logger(f"extractor.stream", level=logging.DEBUG)
    threadpool = MultiThreading(max_workers=4)

    def __init__(self) -> None: pass

    def build_unified_stream_url(self, id: str, idx: int, content_type: Optional[str] = None) -> str:
        if not TUNNEL_URL:
            raise Exception("TUNNEL_URL is not set. Please set it in the config.")
        if content_type == 'video/mp4': return TUNNEL_URL + f"/redirect.mp4?id={id}&idx={idx}"
        if content_type == 'application/vnd.apple.mpegurl': return TUNNEL_URL + f"/redirect.m3u8?id={id}&idx={idx}"
        return TUNNEL_URL + f"/redirect?id={id}&idx={idx}"

    def build_unified_subtitle_url(self, id: str, idx: int, subtitle_idx: int) -> str:
        if not TUNNEL_URL:
            raise Exception("TUNNEL_URL is not set. Please set it in the config.")
        return TUNNEL_URL + f"/redirect.srt?id={id}&idx={idx}&subidx={subtitle_idx}"

    def build_web_response(self, id: str, type: str, streams: List[WebResponse], stream_idx: int, unified: bool = False) -> List[WebResponse]:
        imdb_id = id.split(':')[0] if type == 'series' else id
        responses: List[WebResponse] = []
        for idx, stream in enumerate(streams):
            title = "from\n" + stream["title"]
            subtitles: List[Subtitle] = [
                {
                    **subtitle,
                    "url": self.build_unified_subtitle_url(id, idx, subtitle_idx),
                    "id": "synced",
                    "label": "Synced Subtitle",
                    "subtitleFileName": "synced_subtitle.srt",
                }
                if subtitle.get("synced") is True
                else subtitle
                for subtitle_idx, subtitle in enumerate(stream["subtitles"])
            ]
            if subtitles:
                sync_states = [subtitle.get("synced") for subtitle in subtitles]
                if all(sync_state is True for sync_state in sync_states):
                    status = "💬 Synced"
                elif any(sync_state is None for sync_state in sync_states):
                    status = "💬 Syncing"
                elif any(sync_state is True for sync_state in sync_states):
                    status = "💬 Partial sync"
                else:
                    status = "💬 Sync failed"
                title += f" ({status})"

            responses.append(
                WebResponse(
                    title=title,
                    name=stream["name"],
                    url=(
                        stream["url"] + f"&index={stream_idx}:{idx}"
                        if not unified
                        else self.build_unified_stream_url(id, idx, stream["contentType"])
                    ),
                    headers={},
                    subtitles=subtitles,
                    contentType=stream["contentType"],
                    behaviorHints=BehaviorHints(bingeGroup=imdb_id),
                    cacheMaxAge=0,
                    staleRevalidate=0,
                    staleError=0,
                )
            )
        return responses

    def extract(self, id: str, type: str, seek: int = 1, user_agent: Optional[str] = None) -> List[WebResponse] | None:
        cache: Optional[dict[str, Any]] = self.web_cache.get(id, USE_CACHE_UPTO)
        current_index: int = cache.get('current_index', 0) if cache else 0
        stream_length: int = len(cache.get('streams', [])) if cache else 0
        seek_state: int = cache.get('seek_state', 0) if cache else 0
        extend: bool = True if cache else False

        self.logger.debug(f"Extracting streams for ID {id} with type {type}. Current index: {current_index}, Stream length: {stream_length}, Seek state: {seek_state}")

        
        def append_id_to_streams(streams: List[WebResponse]) -> List[WebResponse]:
            return [
                {
                    **streams[idx],
                    'url': streams[idx]['url'] + f"&id={id}"
                }
                for idx in range(len(streams))
            ]
        

        def subtitle_sync() -> None:
            cached_results: Optional[dict[str, Any]] = self.web_cache.get(id, USE_CACHE_UPTO)
            if not cached_results:
                self.logger.error(f"No cached streams available for subtitle sync for ID {id}.")
                return

            try:
                external_subtitles = open_subtitles.get_subtitles(id, type=type, lang="eng") # [:1]
                # TODO: If there are multiple streams, we do not want to sync subs for all of the again.
            except (RequestException, ValueError) as error:
                self.logger.warning(
                    f"Unable to fetch OpenSubtitles for {id}; using included subtitles: {error}"
                )
                external_subtitles = []

            stream_groups: List[List[WebResponse]] = cached_results.get("streams", [])
            subtitle_syncer = Subtitles()
            for stream_group in stream_groups:
                for stream_response in stream_group:
                    subtitles: List[Subtitle] = stream_response["subtitles"]
                    if external_subtitles:
                        subtitles = external_subtitles.copy()

                    if subtitles:
                        # subtitles = OpenSubtitles().get_subtitles(imdb_id, "movie", lang="eng")
                        # response: WebResponse = {
                        #     "title": "subtitle alignment test",
                        #     "name": "subtitle alignment test",
                        #     "url": hsl_url,
                        #     "headers": {},
                        #     "subtitles": subtitles,
                        #     "contentType": None,
                        #     "behaviorHints": None,
                        #     "cacheMaxAge": None,
                        #     "staleRevalidate": None,
                        #     "staleError": None,
                        # }
                        response_for_sync: WebResponse = {
                            **stream_response,
                            "subtitles": subtitles,
                        }
                        synced_subtitles: List[Subtitle] = subtitle_syncer.sync_subtitles(
                            id,
                            response_for_sync,
                            type,
                        )
                        if synced_subtitles:
                            self.web_cache.update(
                                id,
                                stream_response["url"],
                                synced_subtitles,
                            )
                        else:
                            unsynced_subtitles: List[Subtitle] = [
                                {**sub, "synced": False} for sub in subtitles
                            ]
                            self.web_cache.update(
                                id,
                                stream_response["url"],
                                unsynced_subtitles,
                            )
                    else:
                        self.logger.error(f"Unable to sync subtitle, no subtitle found for id '{id}'")


        def process_results(tasks: List[Callable[[Any], Optional[List[WebResponse]]]], seek: int, extend: bool = True) -> List[WebResponse] | None:
            nonlocal seek_state
            if seek > len(tasks): seek = len(tasks)
            self.logger.debug(f"Using states 'current_index': {current_index}, 'stream_length': {stream_length}, 'seek_state': {seek_state}")
            results_iter = self.threadpool.get_all(tasks[seek_state:seek_state+seek])
            seek_state += seek
            first_result: Optional[List[WebResponse]] = next(results_iter, None)
            external_subtitles = OpenSubtitles().get_subtitles(id, type=type, lang="eng")


            if first_result:
                first_result = append_id_to_streams(first_result)
                self.logger.debug(f"First result obtained, caching and draining remaining results for ID {id}, first result: {first_result}")

                if external_subtitles:
                    # Replaces subtitles
                    for result in first_result:
                        result['subtitles'] = external_subtitles

                if extend:
                    self.logger.info(f"Extending web cache for ID {id} with seek_state {seek_state}")
                    # if extend_cache: self.web_cache.extend(id, first_result, seek_state=seek_state)
                    self.web_cache.extend(id, first_result, seek_state=seek_state)
                else:
                    self.logger.info(f"Setting web cache for ID {id} with seek_state {seek_state}")
                    self.web_cache.set(id, first_result, seek_state=seek_state)

                def _cache_responses(iter_obj: Iterator[Optional[List[WebResponse]]], fetched_count: int) -> int:
                    for resp in iter_obj:
                        if resp:
                            fetched_count += 1
                            resp = append_id_to_streams(resp)
                            if external_subtitles:
                                for result in resp:
                                    result['subtitles'] = external_subtitles
                            self.web_cache.extend(id, resp, seek_state=seek_state)
                    return fetched_count

                def drain_remaining(iterator: Iterator[Optional[List[WebResponse]]], seek: int) -> None:
                    nonlocal seek_state
                    fetched = _cache_responses(iterator, 1)  # +1 for first_result

                    while fetched < seek and seek_state < len(tasks):
                        needed = min(seek - fetched, len(tasks) - seek_state)
                        self.logger.warning(
                            f"Stream fetch for ID {id} completed with fewer results ({fetched}) than requested ({seek}). Fetching {needed} more."
                        )
                        extra_iter = self.threadpool.get_all(tasks[seek_state:seek_state + needed])
                        seek_state += needed
                        fetched = _cache_responses(extra_iter, fetched)

                    if fetched < seek:
                        self.logger.error(
                            f"Stream fetch for ID {id} ran out of tasks ({seek_state}/{len(tasks)}) with fewer results ({fetched}) than requested ({seek})."
                        )

                    subtitle_sync()

                self.threadpool.run_in_background(lambda _, iterator=results_iter: drain_remaining(iterator, seek))
                if not TUNNEL_URL: raise Exception("TUNNEL_URL is not set. Please set it in the config.")
                if not user_agent: return self.build_web_response(id, type, first_result, 0, unified=True)
                else: return self.build_web_response(id, type, first_result, 0, unified=True)
                

        movie_scrapers: List[Tuple[Callable[[str], Optional[List[WebResponse]]], str]] = [
            # (lambda _: [result] if (result := showbox_scraper.get_movie(id)) else None, 'showbox'),
            (lambda tmdb_id: [result] if (result := atlantic_scraper.get_movie(tmdb_id)) else None, 'atlantic'),
            (lambda tmdb_id: [result] if (result := sevenmovies_scraper.get_movie(tmdb_id)) else None, 'sevenmovies'),
            (lambda tmdb_id: [result] if (result := movy_scraper.get_movie(tmdb_id)) else None, 'movy'),
            (lambda tmdb_id: [result] if (result := cinejoy_scraper.get_movie(tmdb_id)) else None, 'cinejoy'),
            (lambda tmdb_id: [result] if (result := vsembed_scraper.get_movie(tmdb_id)) else None, 'vsembed'),
            (lambda tmdb_id: [result] if (result := vidsrc_scraper.get_movie(tmdb_id)) else None, 'vidsrc'),
            (lambda tmdb_id: [result] if (result := link.get_movie(tmdb_id)) else None, 'link'),
            (lambda tmdb_id: [result] if (result := meridian.get_movie(tmdb_id)) else None, 'meridian'),
            (lambda tmdb_id: [result] if (result := lul.get_movie(tmdb_id)) else None, 'lul'),
            (lambda tmdb_id: [result] if (result := subtitulado.get_movie(tmdb_id)) else None, 'subtitulado'),
            # (lambda tmdb_id: [result] if (result := vidnest_general_scraper.get_movie(tmdb_id)) else None, 'vidnest'),
        ]

        series_scrapers: List[Tuple[Callable[[str, str, str], Optional[List[WebResponse]]], str]] = [
            # (lambda _, s, e: [result] if (result := showbox_scraper.get_series(id.split(":")[0], s, e)) else None, 'showbox'),
            (lambda tmdb_id, s, e: [result] if (result := atlantic_scraper.get_series(tmdb_id, s, e)) else None, 'atlantic'),
            (lambda tmdb_id, s, e: [result] if (result := sevenmovies_scraper.get_series(tmdb_id, s, e)) else None, 'sevenmovies'),
            (lambda tmdb_id, s, e: [result] if (result := movy_scraper.get_series(tmdb_id, s, e)) else None, 'movy'),
            (lambda tmdb_id, s, e: [result] if (result := cinejoy_scraper.get_series(tmdb_id, s, e)) else None, 'cinejoy'),
            (lambda tmdb_id, s, e: [result] if (result := vsembed_scraper.get_series(tmdb_id, s, e)) else None, 'vsembed'),
            (lambda tmdb_id, s, e: [result] if (result := vidsrc_scraper.get_series(tmdb_id, s, e)) else None, 'vidsrc'),
            (lambda tmdb_id, s, e: [result] if (result := link.get_series(tmdb_id, s, e)) else None, 'link'),
            (lambda tmdb_id, s, e: [result] if (result := meridian.get_series(tmdb_id, s, e)) else None, 'meridian'),
            (lambda tmdb_id, s, e: [result] if (result := lul.get_series(tmdb_id, s, e)) else None, 'lul'),
            (lambda tmdb_id, s, e: [result] if (result := subtitulado.get_series(tmdb_id, s, e)) else None, 'subtitulado'),
            # (lambda tmdb, s, e: [result] if (result := vidnest_general_scraper.get_series(tmdb, s, e)) else None, 'vidnest'),
        ]

        anime_series_scrapers: List[Tuple[Callable[[Optional[str], Optional[str], Optional[str], Optional[str], str, Optional[str], str, str], Optional[List[WebResponse]]], str]] = [
            (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: [result] if (result := showbox_scraper.get_series(id.split(":")[0], season, episode)) else None, 'showbox'),
            (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: result if (ani_id and ani_eps) and (result := yomi_scraper.get_series(ani_id, ani_eps)) else None, 'yomi'),
            (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: result if (mal_id and mal_eps) and (result := anikoto_scraper.get_series(mal_id, mal_eps)) else None, 'anikoto'),
            (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: result if (ani_id and ani_eps) and (result := four_animo_scraper.get_series(ani_id, ani_eps)) else None, '4animo'),
            (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: result if (ani_id and ani_eps) and (result := vidnest_scraper.get_series(ani_id, ani_eps)) else None, 'vidnest'),
            # (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: [result] if (result := miruro_scraper.get_series(mal_id, mal_eps)) else None, 'miruro'),
            # (lambda ani_id, ani_eps, mal_id, mal_eps, imdb_id, tmdb_id, season, episode: [result] if (result := miruro_scraper.get_series(ani_id, ani_eps)) else None, 'miruro'),
        ]

        if type == 'movie':
            tmdb_id = self.tmdb_client.imdb_to_tmdb(id)
            if not tmdb_id:
                self.logger.warning(f"No TMDB ID found for IMDB ID {id}")
                return None
            
            # Regional logic
            orig_lang = self.tmdb_client.get_original_lang(id)
            release_year = self.tmdb_client.get_release_year(id)
            if orig_lang in ['ta', 'ml', 'kn', 'hi'] and release_year:
                self.logger.info(f"Original language is {orig_lang}, using regional scrapers for ID {id} (TMDB ID: {tmdb_id})")
                title = self.tmdb_client.get_title(id)
                if title:
                    tasks: List[Callable[[Any], Optional[List[WebResponse]]]] = [
                        lambda _: tamilmv_scraper.get_movie(title, release_year),
                        lambda _: moviesda_scraper.get_movie(title, release_year),
                        lambda _: tamilblasters_scraper.get_movie(title, release_year, threadpool=self.threadpool),
                    ]
                    return process_results(tasks, 1, extend=extend)
            
            tasks_movie: List[Callable[[str], Optional[List[WebResponse]]]] = [
                lambda _, f=func: f(tmdb_id or "unknown")
                for func, _ in movie_scrapers
            ]
            return process_results(tasks_movie, seek, extend=extend)

        else:  # Series
            imdb_id, season, episode = id.split(':')
            tmdb_id = self.tmdb_client.imdb_to_tmdb(imdb_id)
            if not tmdb_id:
                self.logger.warning(f"No TMDB ID found for IMDB ID {imdb_id}")
                return None
            
            # orig_lang = self.tmdb_client.get_original_lang(imdb_id)
            # if orig_lang == "ja":

            mal_id, mal_eps = anibride.get_mal_info(imdb_id, season, episode)
            ani_id, ani_eps = anibride.get_anilist_info(imdb_id, season, episode)

            tasks_series: List[Callable[[Tuple[str, str, str]], Optional[List[WebResponse]]]] = [
                lambda _, f=func: f(tmdb_id or "unknown", season, episode)
                for func, _ in series_scrapers
            ]
            if (mal_id and mal_eps) or (ani_id and ani_eps):
                tasks_anime_series: List[Callable[[Tuple[Any]], Optional[List[WebResponse]]]] = [
                    lambda _, f=func: f(ani_id, ani_eps, mal_id, mal_eps, id, tmdb_id, season, episode)
                    for func, _ in anime_series_scrapers
                ]

                return process_results(tasks_anime_series + tasks_series, seek, extend=extend)

            else:
                return process_results(tasks_series, seek, extend=extend)


if __name__ == '__main__':
    extractor  = StreamExtractor()

    print(extractor.extract('tt22084616', 'movie'))
