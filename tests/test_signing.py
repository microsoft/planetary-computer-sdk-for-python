import os
import json
import unittest
from urllib.parse import parse_qs, urlparse
from pathlib import Path
from typing import Iterator
import warnings
from datetime import datetime, timedelta, timezone
import pystac
import pytest
from requests.exceptions import RetryError

import responses
import requests

import planetary_computer as pc
from planetary_computer.utils import parse_blob_url, is_fsspec_asset, parse_adlfs_url
from planetary_computer.sas import get_token, TOKEN_CACHE
from planetary_computer.settings import Settings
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


EXPORT_URL = "https://managed.blob.core.windows.net/items/export/part.parquet"
SIGN_ENDPOINT = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"


@pytest.fixture
def sign_endpoint_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    TOKEN_CACHE.clear()
    monkeypatch.setattr(
        Settings,
        "get",
        lambda: Settings(
            sas_url="https://planetarycomputer.microsoft.com/api/sas/v1/token",
            subscription_key="test-key",
        ),
    )
    yield
    TOKEN_CACHE.clear()


def sign_response(url: str, scope: str = "c", minutes: int = 30) -> dict:
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return {
        "href": f"{url}?sv=2023-11-03&sr={scope}&se={expiry}&sig=synthetic",
        "msft:expiry": expiry,
    }


@responses.activate
def test_sign_export_reuses_container_token(sign_endpoint_settings: None) -> None:
    """Signing an HTTPS collection asset and child only requests one container SAS."""
    root = EXPORT_URL.rsplit("/", 1)[0]
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(root))
    collection = get_sample_collection()
    collection.assets = {"geoparquet-items": Asset(root)}

    signed = pc.sign(collection)
    assert collection.assets["geoparquet-items"].href == root
    assert parse_qs(urlparse(signed.assets["geoparquet-items"].href).query)["sig"] == [
        "synthetic"
    ]
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")
    assert len(responses.calls) == 1
    requested_url = responses.calls[0].request.url
    assert requested_url is not None
    assert parse_qs(urlparse(requested_url).query) == {"href": [root]}
    assert responses.calls[0].request.headers["Ocp-Apim-Subscription-Key"] == "test-key"


@responses.activate
@pytest.mark.parametrize("scope", ["b", "d"])
def test_sign_scoped_token_is_not_shared(
    sign_endpoint_settings: None, scope: str
) -> None:
    """A blob- or directory-scoped token is not reused for another URL."""
    other = EXPORT_URL + "/child"
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(EXPORT_URL, scope))
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(other, scope))
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")
    assert pc.sign(other).endswith("sig=synthetic")
    assert len(responses.calls) == 2


@responses.activate
@pytest.mark.parametrize(
    "other",
    [
        EXPORT_URL.replace("/items/", "/other/"),
        EXPORT_URL.replace("managed.", "other."),
    ],
)
def test_sign_container_tokens_are_isolated(
    sign_endpoint_settings: None, other: str
) -> None:
    """Container SAS tokens are never reused across accounts or containers."""
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(EXPORT_URL))
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(other))
    assert pc.sign(EXPORT_URL).endswith("sig=synthetic")
    assert pc.sign(other).endswith("sig=synthetic")
    assert len(responses.calls) == 2


@responses.activate
def test_sign_already_signed_export(sign_endpoint_settings: None) -> None:
    """A signed export URL is returned without requesting another token."""
    signed = EXPORT_URL + "?sig=existing"
    assert pc.sign(signed) == signed
    assert not responses.calls


@responses.activate
def test_sign_refreshes_expiring_token(sign_endpoint_settings: None) -> None:
    """An expiring cached token is replaced before signing another asset."""
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(EXPORT_URL))
    responses.add(responses.GET, SIGN_ENDPOINT, json=sign_response(EXPORT_URL))
    pc.sign(EXPORT_URL)
    next(iter(TOKEN_CACHE.values())).expiry = datetime.now(timezone.utc)
    pc.sign(EXPORT_URL)
    assert len(responses.calls) == 2


@responses.activate
@pytest.mark.parametrize(
    "result",
    [
        {"href": EXPORT_URL, "msft:expiry": None},
        sign_response(EXPORT_URL.replace("managed.", "other.")),
        sign_response(EXPORT_URL.replace("part.parquet", "other.parquet")),
        sign_response(EXPORT_URL, scope="x"),
        sign_response(EXPORT_URL, minutes=0),
    ],
)
def test_sign_rejects_invalid_endpoint_response(
    sign_endpoint_settings: None, result: dict
) -> None:
    """Unsigned, misdirected, unsupported or expired responses are not cached."""
    responses.add(responses.GET, SIGN_ENDPOINT, json=result)
    with pytest.raises(ValueError):
        pc.sign(EXPORT_URL)
    assert not TOKEN_CACHE


@responses.activate
def test_sign_propagates_endpoint_failure(sign_endpoint_settings: None) -> None:
    """A denied signing request cannot silently produce a signed-looking URL."""
    responses.add(responses.GET, SIGN_ENDPOINT, status=403)
    with pytest.raises(requests.HTTPError):
        pc.sign(EXPORT_URL)
    assert not TOKEN_CACHE
