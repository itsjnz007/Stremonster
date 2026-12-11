import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.config import GENERIC_REQUEST_TIMEOUT
import requests
from typing import Dict
from app.core.logger import Logger
from typing import Optional
import logging, time
from app.core.caching import TvdbCache

logger = Logger('anilist', level=logging.INFO)

# Official v3 Direct Production Release Distribution URL
RAW_MAPPINGS_URL = "https://github.com/anibridge/anibridge-mappings/releases/download/v3/mappings.json"
ANI_ZIP_URL = "https://api.ani.zip/mappings?imdb_id=%s"

class AniBridgeV3Resolver:
    """
    In-memory resolver designed to ingest and parse AniBridge v3 specifications
    defined by the 'provider:id[:scope]' descriptor layout.
    """
    def __init__(self):
        self.mappings_db: Dict[str, Dict[str, Dict[str, str]]] # = self.load_database()
        self.cache: TvdbCache = TvdbCache()

    def load_database(self) -> None:
            logger.info(f"Sourcing distribution payload from Release channel...")
            while True:
                try:
                    # Mirroring target distribution binaries
                    response = requests.get(RAW_MAPPINGS_URL, timeout=GENERIC_REQUEST_TIMEOUT)
                    response.raise_for_status()
                    # return response.json()
                    self.mappings_db = response.json()
                    logger.info(f"Successfully bootstrapped database asset file from GitHub Releases.")
                    return
                except Exception as e:
                    logger.error(f"Failed to bootstrap database asset file from GitHub Releases: {e}")
                    time.sleep(5)
            
    def convert_episode(self, source_rule: str, target_rule: str, current_episode: int) -> int:
        def parse_range(rule: str):
            start, end = rule.split("-")
            return int(start), int(end) if end else None

        source_start, source_end = parse_range(source_rule)
        target_start, target_end = parse_range(target_rule)

        # Same range mapping
        if source_rule == target_rule: return current_episode

        # Validate source range if an end is specified
        if source_end is not None and not (source_start <= current_episode <= source_end):
            raise ValueError(
                f"Episode {current_episode} is outside source range {source_start}-{source_end}"
            )

        # Calculate mapped episode
        mapped_ep = target_start + (current_episode - source_start)

        # Validate target range if an end is specified
        if target_end is not None and mapped_ep > target_end:
            raise ValueError(
                f"Mapped episode {mapped_ep} is outside target range "
                f"{target_start}-{target_end}"
            )

        return mapped_ep
    
    def extract_mapping(self, data: Dict[str, Dict[str, str]], extraction_key: str = 'mal'):
        # Look through the dictionary keys
        for key in data.keys():
            if key.startswith(f"{extraction_key}:"):
                # Split the string on the colon and convert the second half to an integer
                mal_id = key.split(":")[1]
                source_dict = data.get(key)
                if not source_dict: return None, None, None
                source_range = list(source_dict.keys())[0]
                target_range = source_dict.get(source_range)
                if not target_range: return None, None, None
                return mal_id, source_range, target_range
        return None, None, None
    
    def get_tvdb_id(self, imdb_id: str) -> Optional[str]:
        tvdb_id: Optional[str] = self.cache.get(imdb_id)
        if not tvdb_id:
            try:
                ani_zip_response = requests.get(ANI_ZIP_URL % imdb_id, timeout=GENERIC_REQUEST_TIMEOUT)
                ani_zip_response.raise_for_status()
                tvdb_id: Optional[str] = ani_zip_response.json().get("mappings", {}).get("thetvdb_id")
            except Exception as e:
                logger.warning(f"Failed to fetch TVDB mapping for IMDB ID {imdb_id}: {e}")
                return None
        if tvdb_id:
            self.cache.set(imdb_id, tvdb_id)
            return tvdb_id
        logger.warning(f"No TVDB mapping found for IMDB ID: {imdb_id}")
        return None

    def get_mal_info(self, imdb_id: str, season: str, episode: str):
        try:
            tvdb_id: Optional[str] = self.get_tvdb_id(imdb_id)
            if not tvdb_id: 
                logger.warning(f"No tvdb mapping found for imdb id: {imdb_id}")
                return None, None
            logger.debug(f"Found tvdb id '{tvdb_id}' mapping for imdb id: {imdb_id}")
            mapping = self.mappings_db.get(f'tvdb_show:{tvdb_id}:s{season}')
            if not mapping: 
                logger.warning(f"Could not find mapping for tvdb_id {tvdb_id}")
                return None, None
            mal_id, source_range, target_range = self.extract_mapping(mapping, 'mal')
            if not mal_id or not source_range or not target_range:
                logger.warning(f'Could not extract mal mapping for tvdb_id {tvdb_id}. mal_id: {mal_id}, source_range: {source_range}, target_range: {target_range}')
                return None, None
            eps_number = self.convert_episode(source_range, target_range, int(episode))
            return mal_id, str(eps_number)
        except Exception as e:
            logger.error(f"Exception while fetching mal info: {e}")
            return None, None
    
    def get_anilist_info(self, imdb_id: str, season: str, episode: str):
        try:
            tvdb_id: Optional[str] = self.get_tvdb_id(imdb_id)
            if not tvdb_id: 
                logger.warning(f"No tvdb mapping found for imdb id: {imdb_id}")
                return None, None
            logger.debug(f"Found tvdb id '{tvdb_id}' mapping for imdb id: {imdb_id}")
            mapping = self.mappings_db.get(f'tvdb_show:{tvdb_id}:s{season}')
            if not mapping: 
                logger.warning(f"Could not find mapping for tvdb_id {tvdb_id}")
                return None, None
            mal_id, source_range, target_range = self.extract_mapping(mapping, 'anilist')
            if not mal_id or not source_range or not target_range:
                logger.warning(f'Could not extract anilist mapping for tvdb_id {tvdb_id}. mal_id: {mal_id}, source_range: {source_range}, target_range: {target_range}')
                return None, None
            eps_number = self.convert_episode(source_range, target_range, int(episode))
            return mal_id, str(eps_number)
        except Exception as e:
            logger.error(f"Exception while fetching anilist info: {e}")
            return None, None
        


if __name__ == "__main__":
    resolver = AniBridgeV3Resolver()
    # print(resolver.get_tvdb_id("tt9307686"))
    mal_id, mal_eps = resolver.get_mal_info("tt0168366", "13", "24")