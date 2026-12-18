import re
import posixpath
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Mapping, Tuple, TypeVar, cast
import collections.abc
from copy import deepcopy
import warnings

from functools import singledispatch
from urllib.parse import (
    urlparse,
    parse_qs,
    parse_qsl,
    unquote,
    unquote_to_bytes,
    urlencode,
    urlunparse,
)
import requests
import requests.adapters
import packaging.version
import pydantic
from pydantic import BaseModel, Field
from pystac import Asset, Item, ItemCollection, STACObjectType, Collection
from pystac.utils import datetime_to_str
from pystac.serialization.identify import identify_stac_object_type
from pystac_client import ItemSearch
import pystac_client
import urllib3.util.retry

from planetary_computer.settings import Settings
from planetary_computer.utils import (
    parse_blob_url,
    parse_adlfs_url,
    is_fsspec_asset,
    is_vrt_string,
    asset_xpr,
)

_PYDANTIC_2_0 = packaging.version.parse(
    pydantic.__version__
) >= packaging.version.parse("2.0.0")


BLOB_STORAGE_DOMAIN = ".blob.core.windows.net"
AssetLike = TypeVar("AssetLike", Asset, Dict[str, Any])


class SASBase(BaseModel):
    """Base model for responses."""

    expiry: datetime = Field(alias="msft:expiry")
    """RFC339 datetime format of the time this token will expire"""

    if _PYDANTIC_2_0:
        model_config = pydantic.ConfigDict(populate_by_name=True)
    else:

        class Config:
            allow_population_by_field_name = True
            json_encoders = {datetime: datetime_to_str}


class SignedLink(SASBase):
    """Signed SAS URL response"""

    href: str
    """The HREF in the format of a URL that can be used in HTTP GET operations"""


class SASToken(SASBase):
    """SAS Token response"""

    token: str
    """The Shared Access (SAS) Token that can be used to access the data
    in, for example, Azure's Python SDK"""

    def sign(self, href: str) -> SignedLink:
        """Signs an href with this token"""
        return SignedLink(
            href=f"{href}?{self.token}", expiry=self.expiry  # type: ignore [call-arg]
        )

    def ttl(self) -> float:
        """Number of seconds the token is still valid for"""
        return (self.expiry - datetime.now(timezone.utc)).total_seconds()


# Cache of signing requests so we can reuse them
# Key is the signing URL, value is the SAS token
TOKEN_CACHE: Dict[str, SASToken] = {}

_GEOCATALOG_EXPORTS: Dict[str, Tuple[str, requests.Session]] = {}
_GEOCATALOG_TIMEOUT = (5, 30)
_SAS_PARAMETERS = {
    "sv",
    "ss",
    "srt",
    "sp",
    "st",
    "se",
    "sip",
    "spr",
    "sig",
    "sr",
    "si",
    "skoid",
    "sktid",
    "skt",
    "ske",
    "sks",
    "skv",
    "saoid",
    "suoid",
    "scid",
    "sdd",
    "ses",
    "rscc",
    "rscd",
    "rsce",
    "rscl",
    "rsct",
}


def _normalize_export_path(path: str) -> Optional[str]:
    segments = []
    for segment in path.split("/"):
        try:
            decoded = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return None
        if (
            decoded in (".", "..")
            or any(c in decoded for c in "/\\%;")
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
        ):
            return None
        segments.append(decoded)
    return "/".join(segments)


def _unsafe_path_may_match_export(path: str, export_path: str) -> bool:
    root = export_path.encode("utf-8")
    try:
        current = path.encode("utf-8")
    except UnicodeEncodeError:
        return True
    for _ in range(16):
        normalized = posixpath.normpath(current.replace(b"\\", b"/"))
        for variant in (current, b"/" + normalized.lstrip(b"/")):
            if variant == root or variant.startswith(root.rstrip(b"/") + b"/"):
                return True
            if b"%" in variant:
                prefix = variant.split(b"%", 1)[0]
                if root.startswith(prefix) or prefix.startswith(
                    root.rstrip(b"/") + b"/"
                ):
                    return True
        decoded = unquote_to_bytes(current)
        if decoded == current:
            return False
        current = decoded
    return True


def _load_geocatalog_export(
    collection_url: str, session: requests.Session
) -> Tuple[str, SASToken]:
    parsed = urlparse(collection_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("A HTTPS collection URL without credentials is required")
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if any(k.lower() in _SAS_PARAMETERS for k, _ in query):
        raise ValueError("The collection URL must not contain SAS parameters")
    query = [(k, v) for k, v in query if k.lower() != "sign"]
    query.append(("sign", "true"))
    request_url = urlunparse(parsed._replace(query=urlencode(query)))
    response = session.get(request_url, timeout=_GEOCATALOG_TIMEOUT)
    response.raise_for_status()
    try:
        href = response.json()["assets"]["geoparquet-items"]["href"]
        export = urlparse(href)
        params = parse_qsl(export.query, keep_blank_values=True)
        keys = [k for k, _ in params]
        values = dict(params)
        if (
            export.scheme != "https"
            or not export.hostname
            or export.netloc.lower() != export.hostname
            or not export.hostname.endswith(BLOB_STORAGE_DOMAIN)
            or len(export.path.strip("/").split("/")) < 2
            or _normalize_export_path(export.path) is None
            or export.params
            or export.fragment
            or len(keys) != len(set(keys))
            or not set(keys).issubset(_SAS_PARAMETERS)
            or not all(values.get(k) for k in ("sig", "se", "sr"))
            or values["sr"] not in ("b", "c", "d")
        ):
            raise ValueError("Invalid signed GeoParquet export URL")
        expiry = datetime.fromisoformat(values["se"].replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            raise ValueError("SAS expiry must include a timezone")
        token = SASToken(token=export.query, expiry=expiry)  # type: ignore [call-arg]
        if token.ttl() < 60:
            raise ValueError("GeoParquet export SAS is expired or close to expiry")
        root = urlunparse(export._replace(query="", fragment=""))
        return root, token
    except (KeyError, TypeError, ValueError):
        raise ValueError("Collection has no valid signed GeoParquet export") from None


def register_geocatalog_collection(
    collection_url: str, session: Optional[requests.Session] = None
) -> None:
    """Cache the signed GeoParquet export for a GeoCatalog collection.

    The collection URL must be an HTTPS GET endpoint, including any required
    API version. A caller-supplied session can provide authentication and is
    reused to refresh the token. Signed URLs and tokens must be kept secret.
    """
    if session is None:
        session = requests.Session()
    root, token = _load_geocatalog_export(collection_url, session)
    export = urlparse(root)
    for existing_root, (source, _) in _GEOCATALOG_EXPORTS.items():
        existing = urlparse(existing_root)
        if (
            source != collection_url
            and existing.hostname == export.hostname
            and _normalize_export_path(existing.path)
            == _normalize_export_path(export.path)
        ):
            raise ValueError("GeoCatalog export is already registered by another URL")
    for old_root, (source, _) in list(_GEOCATALOG_EXPORTS.items()):
        if source == collection_url:
            del _GEOCATALOG_EXPORTS[old_root]
    TOKEN_CACHE["geocatalog:" + collection_url] = token
    _GEOCATALOG_EXPORTS[root] = (collection_url, session)


@singledispatch
def sign(obj: Any, copy: bool = True) -> Any:
    """Sign the relevant URLs belonging to any supported object with a
    Shared Access (SAS) Token, which allows for read access.

    Args:
        obj (Any): The object to sign. Must be one of:
            str (URL), Asset, Item, ItemCollection, or ItemSearch, or a mapping.
        copy (bool): Whether to sign the object in place, or make a copy.
            Has no effect for immutable objects like strings.
    Returns:
        Any: A copy of the object where all relevant URLs have been signed
    """
    raise TypeError(
        "Invalid type, must be one of: str, Asset, Item, ItemCollection, "
        "ItemSearch, or mapping"
    )


def sign_inplace(obj: Any) -> Any:
    """
    Sign the object in place.

    See :func:`planetary_computer.sign` for more.
    """
    return sign(obj, copy=False)


@sign.register(str)
def sign_string(url: str, copy: bool = True) -> str:
    """Sign a URL or VRT-like string containing URLs with a Shared Access (SAS) Token

    Signing with a SAS token allows read access to files in blob storage.

    Args:
        url (str): The HREF of the asset as a URL or a GDAL VRT

            Single URLs can be found on a STAC Item's Asset ``href`` value. Only URLs to
            assets in Azure Blob Storage are signed, other URLs are returned unmodified.

            GDAL VRTs can combine many data sources into a single mosaic. A VRT can be
            built quickly from the GDAL STACIT driver
            https://gdal.org/drivers/raster/stacit.html. Each URL to Azure Blob Storage
            within the VRT is signed.
        copy (bool): No effect.

    Returns:
        str: The signed HREF or VRT
    """
    if is_vrt_string(url):
        return sign_vrt_string(url)
    else:
        return sign_url(url)


def sign_url(url: str, copy: bool = True) -> str:
    """Sign a URL or with a Shared Access (SAS) Token

    Signing with a SAS token allows read access to files in blob storage.

    Args:
        url (str): The HREF of the asset as a URL

            Single URLs can be found on a STAC Item's Asset ``href`` value. Only URLs to
            assets in Azure Blob Storage are signed, other URLs are returned unmodified.
        copy (bool): No effect.

    Returns:
        str: The signed HREF
    """
    candidate = urlparse(url)
    if not candidate.hostname:
        return url
    try:
        hostname = unquote(candidate.hostname, errors="strict").lower()
    except UnicodeDecodeError:
        raise ValueError("Invalid encoded storage hostname") from None
    if not hostname.endswith(BLOB_STORAGE_DOMAIN):
        return url
    parsed_qs = parse_qs(candidate.query)
    if set(parsed_qs) & {"st", "se", "sp", "sig"}:
        #  looks like we've already signed it
        return url

    if "%" in candidate.hostname and _GEOCATALOG_EXPORTS:
        raise ValueError("GeoCatalog export URL has unsafe authority")
    matches = []
    for root, (collection_url, session) in _GEOCATALOG_EXPORTS.items():
        export = urlparse(root)
        if hostname == export.hostname:
            if (
                candidate.scheme != "https"
                or candidate.netloc.lower() != candidate.hostname
                or any(ord(c) < 32 or ord(c) == 127 for c in url)
            ):
                raise ValueError("GeoCatalog export URL has unsafe authority")
            path = _normalize_export_path(candidate.path)
            export_path = _normalize_export_path(export.path)
            if export_path is None:
                raise ValueError("GeoCatalog export URL has unsafe path or query")
            if path is None:
                if _unsafe_path_may_match_export(candidate.path, export_path):
                    raise ValueError("GeoCatalog export URL has unsafe path or query")
                continue
            if path == export_path or path.startswith(export_path.rstrip("/") + "/"):
                matches.append((len(export_path), root, collection_url, session))
    if matches:
        _, root, collection_url, session = max(matches, key=lambda match: match[0])
        export = urlparse(root)
        path = _normalize_export_path(candidate.path)
        export_path = _normalize_export_path(export.path)
        assert path is not None and export_path is not None
        if candidate.query or candidate.fragment or candidate.params:
            raise ValueError("GeoCatalog export URL has unsafe path or query")
        cache_key = "geocatalog:" + collection_url
        token = TOKEN_CACHE.get(cache_key)
        if not token or token.ttl() < 60:
            refreshed_root, token = _load_geocatalog_export(collection_url, session)
            refreshed = urlparse(refreshed_root)
            if (
                refreshed.scheme != export.scheme
                or refreshed.hostname != export.hostname
                or _normalize_export_path(refreshed.path) != export_path
            ):
                raise ValueError("GeoCatalog export URL changed; register it again")
            TOKEN_CACHE[cache_key] = token
        if path != export_path and parse_qs(token.token).get("sr") == ["b"]:
            raise ValueError("A blob-scoped SAS cannot sign descendant URLs")
        return token.sign(url).href

    if candidate.netloc.lower() == "ai4edatasetspublicassets.blob.core.windows.net":
        # special case for public assets storing thumbnails...
        return url
    if not candidate.netloc.lower().endswith(BLOB_STORAGE_DOMAIN):
        return url
    account, container = parse_blob_url(candidate)
    token = get_token(account, container)
    return token.sign(url).href


def _repl_vrt(m: re.Match) -> str:
    # replace all blob-storages URLs with a signed version.
    return sign_url(m.string[slice(*m.span())])


def sign_vrt_string(vrt: str, copy: bool = True) -> str:
    """Sign a VRT-like string containing URLs with a Shared Access (SAS) Token

    Signing with a SAS token allows read access to files in blob storage.

    Args:
        vrt (str): The GDAL VRT

            GDAL VRTs can combine many data sources into a single mosaic. A VRT can be
            built quickly from the GDAL STACIT driver
            https://gdal.org/drivers/raster/stacit.html. Each URL to Azure Blob Storage
            within the VRT is signed.
        copy (bool): No effect.

    Returns:
        str: The signed VRT

    Examples
    --------
    >>> from osgeo import gdal
    >>> from pathlib import Path
    >>> search = (
    ...     "STACIT:\"https://planetarycomputer.microsoft.com/api/stac/v1/search?"
    ...     "collections=naip&bbox=-100,40,-99,41"
    ...     "&datetime=2019-01-01T00:00:00Z%2F..\":asset=image"
    ... )
    >>> gdal.Translate("out.vrt", search)
    >>> signed_vrt = planetary_computer.sign(Path("out.vrt").read_text())
    >>> print(signed_vrt)
    <VRTDataset rasterXSize="161196" rasterYSize="25023">
    ...
    </VRTDataset>
    """
    return asset_xpr.sub(_repl_vrt, vrt)


@sign.register(Item)
def sign_item(item: Item, copy: bool = True) -> Item:
    """Sign all assets within a PySTAC item

    Args:
        item (Item): The Item whose assets that will be signed
        copy (bool): Whether to copy (clone) the item or mutate it inplace.

    Returns:
        Item: An Item where all assets' HREFs have
        been replaced with a signed version. In addition, a "msft:expiry"
        property is added to the Item properties indicating the earliest
        expiry time for any assets that were signed.
    """
    if copy:
        item = item.clone()
    for key in item.assets:
        _sign_asset_in_place(item.assets[key])
    return item


@sign.register(Asset)
def sign_asset(asset: Asset, copy: bool = True) -> Asset:
    """Sign a PySTAC asset

    Args:
        asset (Asset): The Asset to sign
        copy (bool): Whether to copy (clone) the asset or mutate it inplace.

    Returns:
        Asset: An asset where the HREF is replaced with a
        signed version.
    """
    if copy:
        asset = asset.clone()
    return _sign_asset_in_place(asset)


def _sign_asset_in_place(asset: Asset) -> Asset:
    """Sign a PySTAC asset

    Args:
        asset (Asset): The Asset to sign in place

    Returns:
        Asset: Input Asset object modified in place: the HREF is replaced
        with a signed version.
    """
    asset.href = sign(asset.href)
    _sign_fsspec_asset_in_place(asset)
    return asset


def _sign_fsspec_asset_in_place(asset: AssetLike) -> None:
    if isinstance(asset, Asset):
        extra_d = asset.extra_fields
        href = asset.href
    else:
        extra_d = asset
        href = asset["href"]

    if is_fsspec_asset(extra_d):
        key: Optional[str]

        storage_options = None
        for key in ["table:storage_options", "xarray:storage_options"]:
            if key in extra_d:
                storage_options = extra_d[key]
                break
        if storage_options is None:
            storage_options = extra_d.get("xarray:open_kwargs", {}).get(
                "storage_options", None
            )

        if storage_options is None:
            storage_options = (
                extra_d.get("xarray:open_kwargs", {})
                .get("backend_kwargs", {})
                .get("storage_options", None)
            )

        if storage_options is None:
            return
        account = storage_options.get("account_name")
        container = parse_adlfs_url(href)
        if account and container:
            token = get_token(account, container)
            storage_options["credential"] = token.token


def sign_assets(item: Item) -> Item:
    warnings.warn(
        "'sign_assets' is deprecated and will be removed in a future version. Use "
        "'sign_item' instead.",
        FutureWarning,
        stacklevel=2,
    )
    return sign_item(item)


@sign.register(ItemCollection)
def sign_item_collection(
    item_collection: ItemCollection, copy: bool = True
) -> ItemCollection:
    """Sign a PySTAC item collection

    Args:
        item_collection (ItemCollection): The ItemCollection whose assets will be signed
        copy (bool): Whether to copy (clone) the ItemCollection or mutate it inplace.

    Returns:
        ItemCollection: An ItemCollection where all assets'
        HREFs for each item have been replaced with a signed version. In addition,
        a "msft:expiry" property is added to the Item properties indicating the
        earliest expiry time for any assets that were signed.
    """
    if copy:
        item_collection = item_collection.clone()
    for item in item_collection:
        for key in item.assets:
            _sign_asset_in_place(item.assets[key])
    return item_collection


@sign.register(ItemSearch)
def _search_and_sign(search: ItemSearch, copy: bool = True) -> ItemCollection:
    """Perform a PySTAC Client search, and sign the resulting item collection

    Args:
        search (ItemSearch): The ItemSearch whose resulting item assets will be signed
        copy (bool): No effect.

    Returns:
        ItemCollection: The resulting ItemCollection of the search where all assets'
        HREFs for each item have been replaced with a signed version. In addition,
        a "msft:expiry" property is added to the Item properties indicating the
        earliest expiry time for any assets that were signed.
    """
    if pystac_client.__version__ >= "0.5.0":
        items = search.item_collection()
    else:
        items = search.get_all_items()
    return sign(items)


@sign.register(Collection)
def sign_collection(collection: Collection, copy: bool = True) -> Collection:
    if copy:
        # https://github.com/stac-utils/pystac/pull/834 fixed asset dropping
        assets = collection.assets
        collection = collection.clone()
        if assets and not collection.assets:
            collection.assets = deepcopy(assets)

    for key in collection.assets:
        _sign_asset_in_place(collection.assets[key])
    return collection


@sign.register(collections.abc.Mapping)
def sign_mapping(mapping: Mapping, copy: bool = True) -> Mapping:
    """
    Sign a mapping.

    Args:
        mapping (Mapping):

        The mapping (e.g. dictionary) to sign. This method can sign

            * Kerchunk-style references, which signs all URLs under the
              ``templates`` key. See https://fsspec.github.io/kerchunk/
              for more.
            * STAC items
            * STAC collections
            * STAC ItemCollections

        copy: Whether to copy (clone) the mapping or mutate it inplace.
    Returns:
        signed (Mapping): The dictionary, now with signed URLs.
    """
    if copy:
        mapping = deepcopy(mapping)

    types = (STACObjectType.ITEM, STACObjectType.COLLECTION)
    if all(k in mapping for k in ["version", "templates", "refs"]):
        for k, v in mapping["templates"].items():
            mapping["templates"][k] = sign_url(v)

    elif identify_stac_object_type(cast(Dict[str, Any], mapping)) in types:
        for k, v in mapping["assets"].items():
            v["href"] = sign_url(v["href"])
            _sign_fsspec_asset_in_place(v)

    elif mapping.get("type") == "FeatureCollection" and mapping.get("features"):
        for feature in mapping["features"]:
            for k, v in feature.get("assets", {}).items():
                v["href"] = sign_url(v["href"])
                _sign_fsspec_asset_in_place(v)

    return mapping


sign_reference_file = sign_mapping


def get_token(
    account_name: str,
    container_name: str,
    retry_total: int = 10,
    retry_backoff_factor: float = 0.8,
) -> SASToken:
    """
    Get a token for a container in a storage account.

    This will use a token from the cache if it's present and not too close
    to expiring. The generated token will be placed in the token cache.

    Args:
        account_name (str): The storage account name.
        container_name (str): The storage container name.
        retry_total (int): The number of allowable retry attempts for REST API calls.
            Use retry_total=0 to disable retries. A backoff factor to apply between
            attempts.
        retry_backoff_factor (float): A backoff factor to apply between attempts
        after the second try (most errors are resolved immediately by a second
        try without a delay). Retry policy will sleep for:

        ``{backoff factor} * (2 ** ({number of total retries} - 1))`` seconds.
        If the backoff_factor is 0.1, then the retry will sleep for
        [0.0s, 0.2s, 0.4s, ...] between retries. The default value is 0.8.

    Returns:
        SASToken: the generated token
    """
    settings = Settings.get()
    token_request_url = f"{settings.sas_url}/{account_name}/{container_name}"
    token = TOKEN_CACHE.get(token_request_url)

    # Refresh the token if there's less than a minute remaining,
    # in order to give a small amount of buffer
    if not token or token.ttl() < 60:
        session = requests.Session()
        retry = urllib3.util.retry.Retry(
            total=retry_total,
            backoff_factor=retry_backoff_factor,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        adapter = requests.adapters.HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        response = session.get(
            token_request_url,
            headers=(
                {"Ocp-Apim-Subscription-Key": settings.subscription_key}
                if settings.subscription_key
                else None
            ),
        )
        response.raise_for_status()

        token = SASToken(**response.json())
        if not token:
            raise ValueError(f"No token found in response: {response.json()}")
        TOKEN_CACHE[token_request_url] = token
    return token
