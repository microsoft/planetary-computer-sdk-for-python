import os
import json
import unittest
from urllib.parse import parse_qs, urlparse
from pathlib import Path
import warnings
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import pystac
import pytest
from requests.exceptions import RetryError

import responses
import requests

import planetary_computer as pc
from planetary_computer.utils import parse_blob_url, is_fsspec_asset, parse_adlfs_url
from planetary_computer.sas import get_token, TOKEN_CACHE
import planetary_computer.sas as sas
from pystac import Asset, Item, ItemCollection
from pystac_client import ItemSearch


ACCOUNT_NAME = "naipeuwest"
CONTAINER_NAME = "naip"
TOKEN_REQUEST_URL = (
    "https://planetarycomputer.microsoft.com/api/sas/v1/token/naipeuwest/naip"
)

EXP_IMAGE = f"https://{ACCOUNT_NAME}.blob.core.windows.net/{CONTAINER_NAME}/01.tif"
EXP_METADATA = f"https://{ACCOUNT_NAME}.blob.core.windows.net/{CONTAINER_NAME}/01.txt"
EXP_THUMBNAIL = f"https://{ACCOUNT_NAME}.blob.core.windows.net/{CONTAINER_NAME}/01.jpg"

SENTINEL_THUMBNAIL = (
    "https://sentinel2l2a01.blob.core.windows.net/sentinel2-l2/10/T/ET/2020/10/02/"
    "S2B_MSIL2A_20201002T191229_N0212_R056_T10TET_20201004T193349.SAFE"
    "/GRANULE/L2A_T10TET_A018672_20201002T192031/QI_DATA/T10TET_20201002T191229_PVI.tif"
)

PC_SEARCH_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
HERE = Path(__file__).parent


def resolve(item: Item) -> Item:
    item.resolve_links()
    return item


def get_sample_item() -> Item:
    file_path = os.fspath(HERE.joinpath("data-files/sample-item.json"))
    return resolve(Item.from_file(file_path))


def get_sample_zarr_item() -> Item:
    file_path = os.fspath(HERE.joinpath("data-files/sample-zarr-item.json"))
    return resolve(Item.from_file(file_path))


def get_sample_zarr_open_dataset_item() -> Item:
    file_path = os.fspath(
        HERE.joinpath("data-files/sample-zarr-open-dataset-item.json")
    )
    return resolve(Item.from_file(file_path))


def get_sample_tabular_item() -> Item:
    file_path = os.fspath(HERE.joinpath("data-files/sample-tabular-item.json"))
    return resolve(Item.from_file(file_path))


def get_sample_item_collection() -> ItemCollection:
    return ItemCollection([get_sample_item()])


def get_sample_references() -> dict:
    with open(os.fspath(HERE.joinpath("data-files/sample-reference-file.json"))) as f:
        references = json.load(f)
    return references


def get_sample_collection() -> pystac.Collection:
    with open(os.fspath(HERE.joinpath("data-files/sample-collection.json"))) as f:
        collection = json.load(f)
    return pystac.Collection.from_dict(collection)


class TestSigning(unittest.TestCase):
    def assertRootResolved(self, item: Item) -> None:
        root_link = item.get_root_link()
        self.assertIsNotNone(root_link)
        assert root_link  # for type checker
        self.assertTrue(root_link.is_resolved())

    def assertSigned(self, url: str) -> None:
        # Ensure the signed item has an "se" URL parameter added to it,
        # which indicates it has been signed
        parsed_url = urlparse(url)
        query_params = parse_qs(parsed_url.query)
        self.assertIsNotNone(query_params["se"])

    def test_parse_blob_url(self) -> None:
        account, container = parse_blob_url(urlparse(EXP_IMAGE))
        self.assertEqual(ACCOUNT_NAME, account)
        self.assertEqual(CONTAINER_NAME, container)

    def test_signed_url(self) -> None:
        self.assertSigned(pc.sign(EXP_IMAGE))

    def test_unsigned_assets(self) -> None:
        item = get_sample_item()

        # Simple test to ensure the sample image has the data we're expecting
        self.assertEqual(EXP_IMAGE, item.assets["image"].href)
        self.assertEqual(EXP_METADATA, item.assets["metadata"].href)
        self.assertEqual(EXP_THUMBNAIL, item.assets["thumbnail"].href)

    def verify_signed_urls_in_item(self, signed_item: Item) -> None:
        for key in ["image", "metadata", "thumbnail"]:
            signed_url = signed_item.assets[key].href
            self.assertSigned(signed_url)

    def verify_asset_owner(self, signed_item: Item) -> None:
        for asset in signed_item.assets.values():
            self.assertIs(asset.owner, signed_item)

    def test_signed_assets(self) -> None:
        signed_item = pc.sign(get_sample_item())
        self.verify_signed_urls_in_item(signed_item)
        self.verify_asset_owner(signed_item)
        self.assertRootResolved(signed_item)

    def test_read_signed_asset(self) -> None:
        signed_href = pc.sign(SENTINEL_THUMBNAIL)
        r = requests.get(signed_href)
        self.assertEqual(r.status_code, 200)

    def test_signed_item_collection(self) -> None:
        signed_item_collection = pc.sign(get_sample_item_collection())
        self.assertEqual(len(list(signed_item_collection)), 1)
        for signed_item in signed_item_collection:
            self.verify_signed_urls_in_item(signed_item)
            self.assertRootResolved(signed_item)

    def test_search_and_sign(self) -> None:
        # Filter out a resource warning coming from within the pystac-client search
        warnings.simplefilter("ignore", ResourceWarning)

        search = ItemSearch(
            url=PC_SEARCH_URL,
            bbox=(-73.21, 43.99, -73.12, 44.05),
            collections=CONTAINER_NAME,
            limit=1,
            max_items=1,
            datetime="2018-01-01/2018-12-31",
        )
        signed_item_collection = pc.sign(search)
        self.assertEqual(len(list(signed_item_collection)), 1)
        for signed_item in signed_item_collection:
            self.verify_signed_urls_in_item(signed_item)

    def test_sign_assets_deprecated(self) -> None:
        item = get_sample_item()
        with self.assertWarns(FutureWarning):
            pc.sign_assets(item)

    def test_public_api(self) -> None:
        item = get_sample_item()

        self.assertEqual(type(pc.sign(item)), type(pc.sign_item(item)))
        self.assertEqual(
            type(pc.sign(item.assets["image"])),
            type(pc.sign_asset(item.assets["image"])),
        )
        self.assertEqual(
            type(pc.sign(item.assets["image"].href)),
            type(pc.sign_url(item.assets["image"].href)),
        )

    def test_get_token(self) -> None:
        result = get_token(account_name=ACCOUNT_NAME, container_name=CONTAINER_NAME)
        self.assertIn(TOKEN_REQUEST_URL, TOKEN_CACHE)
        self.assertIsInstance(result.token, str)
        self.assertEqual(result.token, TOKEN_CACHE[TOKEN_REQUEST_URL].token)

        result2 = get_token(account_name=ACCOUNT_NAME, container_name=CONTAINER_NAME)
        self.assertIs(result, result2)

    def test_sign_zarr_item(self) -> None:
        item = get_sample_zarr_item()
        result = pc.sign(item)
        self.assertIn(
            "credential",
            result.assets["zarr-abfs"].extra_fields["xarray:storage_options"],
        )
        self.assertRootResolved(item)

    def test_sign_zarr_open_dataset_item(self) -> None:
        item = get_sample_zarr_open_dataset_item()
        result = pc.sign(item)
        self.assertIn(
            "credential",
            result.assets["zarr-abfs"].extra_fields["xarray:open_kwargs"][
                "storage_options"
            ],
        )
        self.assertRootResolved(item)

    def test_sign_zarr_open_dataset_nested_item(self) -> None:
        # nest inside backend_kwargs
        item = get_sample_zarr_open_dataset_item()
        extra_fields = item.assets["zarr-abfs"].extra_fields
        extra_fields["xarray:open_kwargs"]["backend_kwargs"]["storage_options"] = (
            extra_fields["xarray:open_kwargs"].pop("storage_options")
        )

        result = pc.sign(item)
        self.assertIn(
            "credential",
            result.assets["zarr-abfs"].extra_fields["xarray:open_kwargs"][
                "backend_kwargs"
            ]["storage_options"],
        )
        self.assertRootResolved(item)

    def test_sign_tabular_item(self) -> None:
        item = get_sample_tabular_item()
        result = pc.sign(item)
        self.assertIn(
            "credential", result.assets["data"].extra_fields["table:storage_options"]
        )
        self.assertRootResolved(item)

    def test_sign_vrt(self) -> None:
        vrt_string = Path(HERE / "data-files/stacit.vrt").read_text()
        self.assertEqual(vrt_string.count("?st"), 0)
        result = pc.sign(vrt_string)
        self.assertGreater(result.count("?st"), 0)

    def test_sign_references_file(self) -> None:
        references = get_sample_references()
        result = pc.sign(references)
        for v in result["templates"].values():
            self.assertSigned(v)

    def test_no_double_sign_url(self) -> None:
        result = pc.sign(SENTINEL_THUMBNAIL)
        result2 = pc.sign(result)
        assert result == result2

    def test_sign_item_dict(self) -> None:
        item_dict = get_sample_item().to_dict()
        result = pc.sign(item_dict)
        self.assertSigned(result["assets"]["image"]["href"])

    def test_sign_fsspec_item_dict(self) -> None:
        item_dict = get_sample_zarr_open_dataset_item().to_dict()
        result = pc.sign(item_dict)
        self.assertIn(
            "credential",
            result["assets"]["zarr-abfs"]["xarray:open_kwargs"]["storage_options"],
        )

    def test_sign_unknown_raises(self) -> None:
        with self.assertRaisesRegex(TypeError, r"Invalid type"):
            pc.sign(object())

    def test_sign_feature_collection(self) -> None:
        item = get_sample_item()
        feature_collection = pystac.ItemCollection([item]).to_dict()
        result = pc.sign(feature_collection)
        self.assertSigned(result["features"][0]["assets"]["image"]["href"])

    def test_sign_item_inplace(self) -> None:
        item = get_sample_item()
        result = pc.sign(item)
        assert result is not item

        result = pc.sign(item, copy=False)
        assert result is item
        self.assertSigned(result.assets["image"].href)

    def test_sign_asset_inplace(self) -> None:
        asset = get_sample_item().assets["image"]
        result = pc.sign(asset)
        assert result is not asset

        result = pc.sign(asset, copy=False)
        assert result is asset
        self.assertSigned(asset.href)

    def test_sign_item_collection_inplace(self) -> None:
        item_collection = pystac.ItemCollection([get_sample_item()])
        result = pc.sign(item_collection)
        assert result is not item_collection

        result = pc.sign(item_collection, copy=False)
        assert result is item_collection
        self.assertSigned(item_collection[0].assets["image"].href)

    def test_sign_collection(self) -> None:
        collection = get_sample_collection()
        result = pc.sign(collection)
        assert result is not collection
        asset = result.assets["zarr-abfs"]
        self.assertIn(
            "credential",
            asset.extra_fields["xarray:open_kwargs"]["storage_options"],
        )

        result = pc.sign(collection, copy=False)
        assert result is collection
        asset = result.assets["zarr-abfs"]
        self.assertIn(
            "credential",
            asset.extra_fields["xarray:open_kwargs"]["storage_options"],
        )

    def test_sign_collection_dict(self) -> None:
        collection_dict = get_sample_collection().to_dict()
        result = pc.sign(collection_dict)
        self.assertIn(
            "credential",
            result["assets"]["zarr-abfs"]["xarray:open_kwargs"]["storage_options"],
        )

    def test_sign_inplace(self) -> None:
        item = get_sample_item()
        result = pc.sign_inplace(item)
        self.assertIs(result, item)
        self.assertSigned(result.assets["image"].href)


class TestUtils(unittest.TestCase):
    def test_parse_adlfs_url(self) -> None:
        result = parse_adlfs_url("abfs://my-container/my/path.ext")
        self.assertEqual(result, "my-container")

        result = parse_adlfs_url("az://my-container/my/path.ext")
        self.assertEqual(result, "my-container")

        result = parse_adlfs_url("s3://my-container/my/path.ext")
        self.assertIsNone(result)

        result = parse_adlfs_url("https://planetarycomputer.microsoft.com")
        self.assertIsNone(result)

    def test_is_fsspec_url(self) -> None:
        asset = Asset(
            "adlfs://my-container/my/path.ext",
            extra_fields={"table:storage_options": {"account_name": "foo"}},
        )
        self.assertTrue(is_fsspec_asset(asset))

        asset = Asset(
            "adlfs://my-container/my/path.ext",
            extra_fields={"table:storage_options": {}},
        )
        self.assertFalse(is_fsspec_asset(asset))

        asset = Asset("adlfs://my-container/my/path.ext")
        self.assertFalse(is_fsspec_asset(asset))

        asset = Asset(
            "adlfs://my-container/my/path.ext",
            extra_fields={"xarray:storage_options": {"account_name": "foo"}},
        )
        self.assertTrue(is_fsspec_asset(asset))

        asset = Asset(
            "adlfs://my-container/my/path.ext",
            extra_fields={"xarray:storage_options": {}},
        )
        self.assertFalse(is_fsspec_asset(asset))

        asset = Asset("adlfs://my-container/my/path.ext")
        self.assertFalse(is_fsspec_asset(asset))


@responses.activate
def test_retry() -> None:
    TOKEN_CACHE.clear()
    rsp1 = responses.Response(
        method="GET",
        url="https://planetarycomputer.microsoft.com/api/sas/v1/token/naipeuwest/naip",
        status=503,
    )
    responses.add(rsp1)

    with pytest.raises(RetryError):
        get_token("naipeuwest", "naip")

    assert rsp1.call_count == 11


GEOCATALOG_URL = "https://catalog.example/stac/collections/demo?api-version=2025-04-30"
EXPORT_URL = (
    "https://managed.blob.core.windows.net/container/stac-geoparquet/demo.parquet"
)


def export_response(href: str = EXPORT_URL, minutes: int = 30) -> dict:
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return {
        "assets": {
            "geoparquet-items": {
                "href": f"{href}?sv=2023-11-03&sr=c&se={expiry}&sig=synthetic"
            }
        }
    }


@pytest.fixture
def geocatalog_cache(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(sas, "TOKEN_CACHE", {})
    monkeypatch.setattr(sas, "_GEOCATALOG_EXPORTS", {})
    session = Mock(spec=requests.Session)
    session.get.return_value.json.return_value = export_response()
    return session


def test_geocatalog_collection_and_assets(geocatalog_cache: Mock) -> None:
    """Collection, asset and child URLs share the export token, not another SAS."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    assert geocatalog_cache.get.call_args.args[0] == GEOCATALOG_URL + "&sign=true"
    collection = get_sample_collection()
    collection.assets = {"geoparquet-items": Asset(EXPORT_URL)}
    signed = pc.sign(collection)
    assert collection.assets["geoparquet-items"].href == EXPORT_URL
    assert parse_qs(urlparse(signed.assets["geoparquet-items"].href).query)["sig"] == [
        "synthetic"
    ]
    assert pc.sign(Asset(EXPORT_URL + "/part.parquet")).href.endswith("sig=synthetic")
    collection_dict = collection.to_dict()
    signed_dict = pc.sign(collection_dict)
    assert signed_dict["assets"]["geoparquet-items"]["href"].endswith("sig=synthetic")
    assert collection_dict["assets"]["geoparquet-items"]["href"] == EXPORT_URL
    assert pc.sign(signed.assets["geoparquet-items"].href) == (
        signed.assets["geoparquet-items"].href
    )
    assert pc.sign(EXPORT_URL + "?si=policy&sig=already") == (
        EXPORT_URL + "?si=policy&sig=already"
    )
    assert geocatalog_cache.get.call_count == 1


def test_geocatalog_blob_sas_cannot_sign_descendants(geocatalog_cache: Mock) -> None:
    """A blob-scoped SAS is never sent with a different blob's URL."""
    data = export_response()
    data["assets"]["geoparquet-items"]["href"] = data["assets"]["geoparquet-items"][
        "href"
    ].replace("sr=c", "sr=b")
    geocatalog_cache.get.return_value.json.return_value = data
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")
    assert pc.sign(EXPORT_URL.replace("/demo.", "/%64emo.")).endswith("sig=synthetic")
    with pytest.raises(ValueError, match="blob-scoped SAS"):
        pc.sign(EXPORT_URL + "/part.parquet")


@pytest.mark.parametrize(
    "export_url,asset_url",
    [
        (EXPORT_URL, EXPORT_URL.replace("/demo.", "/%64emo.")),
        (EXPORT_URL.replace("/demo.", "/de%6do."), EXPORT_URL),
        (EXPORT_URL, EXPORT_URL.replace("managed.blob.", "MANAGED.BLOB.")),
        (EXPORT_URL.replace("managed.blob.", "MANAGED.BLOB."), EXPORT_URL),
        (EXPORT_URL, EXPORT_URL.replace("/container/", "/%63ontainer/") + "/part"),
    ],
)
def test_geocatalog_equivalent_urls_use_registered_token(
    export_url: str,
    asset_url: str,
    geocatalog_cache: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Equivalent encodings and host case cannot fall through to a generic SAS."""
    geocatalog_cache.get.return_value.json.return_value = export_response(export_url)
    generic = Mock()
    monkeypatch.setattr(sas, "get_token", generic)
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    assert pc.sign(asset_url).startswith(asset_url + "?sv=")
    assert pc.sign(asset_url).endswith("sig=synthetic")
    generic.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        EXPORT_URL.replace("managed.", "other."),
        EXPORT_URL.replace("/container/", "/other/"),
        EXPORT_URL + "-other",
        EXPORT_URL.replace("/demo.parquet", "/other.parquet"),
        EXPORT_URL.replace("/demo.parquet", "/%64emo.parquet-sibling"),
        EXPORT_URL.replace("/demo.parquet", "/DEMO.parquet"),
        "https://managed.blob.core.windows.net/other/name%2520part",
        "https://managed.blob.core.windows.net/other/name%ZZ",
        EXPORT_URL.replace("/demo.parquet", "/other%2520.parquet"),
        EXPORT_URL + "-sibling%2520part",
    ],
)
def test_geocatalog_does_not_sign_other_exports(
    url: str, geocatalog_cache: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A managed token must not escape its account, container or export prefix."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    other = sas.SASToken(
        token="sig=other",
        **{"msft:expiry": datetime.now(timezone.utc) + timedelta(hours=1)},
    )
    get_other = Mock(return_value=other)
    monkeypatch.setattr(sas, "get_token", get_other)
    assert pc.sign(url) == url + "?sig=other"
    get_other.assert_called_once()


@pytest.mark.parametrize(
    "suffix",
    [
        "?versionid=one",
        "#fragment",
        ";version",
        "/../other",
        "/%2e%2e/other",
        "/%2fother",
        "/%5cother",
        "/%3bother",
        "/%00other",
        "/%252e%252e/other",
        "/%ZZ",
        "/%ff",
    ],
)
def test_geocatalog_rejects_unsafe_matching_url(
    suffix: str, geocatalog_cache: Mock
) -> None:
    """Query variants and path traversal must not receive the cached token."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    with pytest.raises(ValueError, match="unsafe path or query"):
        pc.sign(EXPORT_URL + suffix)


@pytest.mark.parametrize(
    "url",
    [
        EXPORT_URL.replace("/demo.parquet", "/%64emo.parquet%2Fpart"),
        EXPORT_URL.replace("/demo.", "/%64emo.") + "?versionid=one",
        EXPORT_URL.replace("/demo.parquet", "/%2e%2e/demo.parquet"),
        EXPORT_URL.replace("/demo.parquet", "/%64emo.parquet%252fpart"),
        EXPORT_URL.replace("/demo.parquet", "/dem%ZZ.parquet"),
        EXPORT_URL.replace("/container/", "/other/%2e%2e/container/"),
        EXPORT_URL.replace("/container/", "/other%2F..%2Fcontainer/"),
        EXPORT_URL.replace("https://", "http://"),
        EXPORT_URL.replace("managed.blob.", "user@managed.blob."),
        EXPORT_URL.replace("managed.blob.", "%6danaged.blob."),
        EXPORT_URL.replace("managed.blob.", "managed%2Eblob."),
        EXPORT_URL.replace("managed.blob.", "%6fther.blob."),
        EXPORT_URL + "\n",
    ],
)
def test_geocatalog_unsafe_alias_never_falls_back(
    url: str, geocatalog_cache: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unsafe encodings and authorities must not obtain either SAS."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    generic = Mock()
    monkeypatch.setattr(sas, "get_token", generic)
    with pytest.raises(ValueError):
        pc.sign(url)
    generic.assert_not_called()


def test_geocatalog_refresh_equivalent_export_url(geocatalog_cache: Mock) -> None:
    """A change in URL encoding or host case does not change the export identity."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    sas.TOKEN_CACHE.clear()
    geocatalog_cache.get.return_value.json.return_value = export_response(
        EXPORT_URL.replace("managed.blob.", "MANAGED.BLOB.").replace(
            "/demo.", "/%64emo."
        )
    )
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")


def test_geocatalog_uses_most_specific_export(geocatalog_cache: Mock) -> None:
    """Overlapping exports use the most-specific token after decoding paths."""
    nested = Mock(spec=requests.Session)
    nested.get.return_value.json.return_value = export_response(EXPORT_URL + "/nested")
    nested.get.return_value.json.return_value["assets"]["geoparquet-items"]["href"] = (
        nested.get.return_value.json.return_value["assets"]["geoparquet-items"][
            "href"
        ].replace("sig=synthetic", "sig=nested")
    )
    pc.register_geocatalog_collection(GEOCATALOG_URL + "-nested", nested)
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    assert pc.sign(EXPORT_URL.replace("/demo.", "/%64emo.") + "/nested/part").endswith(
        "sig=nested"
    )


def test_geocatalog_unsafe_path_checks_all_registered_exports(
    geocatalog_cache: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrelated first export must not hide an unsafe alias of another."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    second = Mock(spec=requests.Session)
    second_url = EXPORT_URL.replace("/demo.", "/second.")
    second.get.return_value.json.return_value = export_response(second_url)
    pc.register_geocatalog_collection(GEOCATALOG_URL + "-second", second)
    generic = Mock()
    monkeypatch.setattr(sas, "get_token", generic)
    with pytest.raises(ValueError, match="unsafe path or query"):
        pc.sign(second_url + "/%ff")
    generic.assert_not_called()


def test_geocatalog_rejects_duplicate_export_identity(geocatalog_cache: Mock) -> None:
    """Equivalent paths from different sources cannot select the wrong token."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    second = Mock(spec=requests.Session)
    second.get.return_value.json.return_value = export_response(
        EXPORT_URL.replace("/demo.", "/%64emo.")
    )
    with pytest.raises(ValueError, match="already registered"):
        pc.register_geocatalog_collection(GEOCATALOG_URL + "-other", second)
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")


def test_geocatalog_request_timeout(geocatalog_cache: Mock) -> None:
    """Registration and refresh use finite connection and read timeouts."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    assert geocatalog_cache.get.call_args.kwargs["timeout"] == (5, 30)
    sas.TOKEN_CACHE.clear()
    geocatalog_cache.get.side_effect = requests.Timeout("timeout")
    with pytest.raises(requests.Timeout):
        pc.sign(EXPORT_URL)
    assert geocatalog_cache.get.call_args.kwargs["timeout"] == (5, 30)


def test_geocatalog_refresh_and_changed_export(geocatalog_cache: Mock) -> None:
    """Expired or cleared tokens refresh, while moved exports cannot reuse a SAS."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    key = "geocatalog:" + GEOCATALOG_URL
    sas.TOKEN_CACHE[key].expiry = datetime.now(timezone.utc)
    pc.sign(EXPORT_URL)
    assert geocatalog_cache.get.call_count == 2
    sas.TOKEN_CACHE.clear()
    geocatalog_cache.get.return_value.json.return_value = export_response(
        EXPORT_URL + "-new"
    )
    with pytest.raises(ValueError, match="export URL changed"):
        pc.sign(EXPORT_URL)
    assert not sas.TOKEN_CACHE


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"assets": {"geoparquet-items": {"href": EXPORT_URL}}},
        export_response(minutes=0),
        export_response(EXPORT_URL.replace("https://", "http://")),
        export_response(EXPORT_URL + "?versionid=one"),
        export_response("https://managed.blob.core.windows.net/container"),
        export_response(EXPORT_URL + ";version"),
        export_response(EXPORT_URL.replace("/demo.parquet", "/%2e%2e/demo.parquet")),
    ],
)
def test_geocatalog_invalid_response(response: dict, geocatalog_cache: Mock) -> None:
    """Missing, expired, malformed or unsafe exports never enter the cache."""
    geocatalog_cache.get.return_value.json.return_value = response
    with pytest.raises(ValueError, match="no valid signed GeoParquet"):
        pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    assert not sas.TOKEN_CACHE
    assert not sas._GEOCATALOG_EXPORTS


def test_geocatalog_refresh_failure_does_not_fall_back(
    geocatalog_cache: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An authorization failure during refresh must not use the public SAS API."""
    pc.register_geocatalog_collection(GEOCATALOG_URL, geocatalog_cache)
    sas.TOKEN_CACHE.clear()
    geocatalog_cache.get.return_value.raise_for_status.side_effect = requests.HTTPError(
        "forbidden"
    )
    get_other = Mock()
    monkeypatch.setattr(sas, "get_token", get_other)
    with pytest.raises(requests.HTTPError, match="forbidden"):
        pc.sign(EXPORT_URL)
    get_other.assert_not_called()
