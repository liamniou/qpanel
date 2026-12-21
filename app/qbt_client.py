import qbittorrentapi
from urllib.parse import urlparse
import logging

logger = logging.getLogger(__name__)

def get_client(instance, requests_args=None):
    """Creates and returns a qBittorrent client instance."""
    parsed_url = urlparse(instance.host)
    
    host = parsed_url.hostname
    port = parsed_url.port
    
    # Prepend scheme if it's missing, default to http
    scheme = parsed_url.scheme or 'http'
    full_host_url = f"{scheme}://{host}:{port}"

    try:
        client = qbittorrentapi.Client(
            host=full_host_url,
            username=instance.username,
            password=instance.password,
            REQUESTS_ARGS=requests_args
        )
        return client
    except Exception as e:
        print(f"Failed to create qBittorrent client for {instance.name}: {e}")
        return None

# Logged-in clients kept for the status checks of pages: logging in takes ~70 ms, a status call on a logged-in
# client a few ms (the client logs in again by itself when its session expires). {instance id: (details, client)}
_status_clients = {}
STATUS_REQUESTS_ARGS = {'timeout': (3.05, 10)}

def status_client(instance):
    """The kept client of the instance, or a new one if there's none yet or its connection details changed."""
    details = (instance.host, instance.username, instance.password)
    kept = _status_clients.get(instance.id)
    if kept and kept[0] == details:
        return kept[1]
    client = get_client(instance, requests_args=STATUS_REQUESTS_ARGS)
    if client:
        _status_clients[instance.id] = (details, client)
    return client

def forget_status_client(instance_id):
    _status_clients.pop(instance_id, None)

def get_all_torrents(client, **kwargs):
    """
    Retrieves ALL torrents from qBittorrent in a single request.

    Don't paginate with limit/offset: qBittorrent resets an offset >= the torrent count to 0,
    so a count that's an exact multiple of the page size would loop forever on the first page.

    Returns an empty list if the request fails.
    """
    try:
        torrents = client.torrents_info(**kwargs)
        logger.info(f"Retrieved total of {len(torrents)} torrents")
        return torrents
    except Exception as e:
        logger.error(f"Error retrieving torrents: {e}")
        return []
