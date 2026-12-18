"""Exercise OPlus OTA deduplication with offline OEM response fixtures."""

import pytest

from fmr_ingest_stock.adapters import AdapterDevice, OfficialMetadataHTTP
from fmr_ingest_stock.adapters.oplus import OPlusAdapter, REGION_CONFIGS
from fmr_ingest_stock.oplus_ota import OPlusPacket


@pytest.mark.parametrize(
    ("digests", "expected"),
    [
        (("a", None, "b", "a"), None),
        (("a", "A", None, "a"), "a"),
        ((None, "a", None, "A"), "a"),
    ],
)
def test_oplus_full_ota_digest_collision(monkeypatch, caplog, digests, expected):
    config = dict(REGION_CONFIGS["SG"], carriers=("1", "2"))
    monkeypatch.setitem(REGION_CONFIGS, "SG", config)
    monkeypatch.setattr(
        "fmr_ingest_stock.adapters.oplus.select_regions_for_model",
        lambda model: ("SG", "IN"),
    )

    class OTAClient:
        def query_update(self, *, model, ota_version, region, nv_carrier, use_pc_channel):
            branch = ota_version.split(".")[1]
            if region == "SG":
                index = (int(nv_carrier) - 1) * 2 + ("A", "B").index(branch)
                digest = digests[index]
            else:
                index = 4
                digest = "c"
            filename = f"package-{index}.zip"
            return OPlusPacket(
                model=model,
                region=region,
                nv_carrier=nv_carrier,
                queried_ota_version=ota_version,
                response_code=200,
                ota_target_version=f"CPH2521_11.{branch}.01_{index:04}_202612180600",
                version_name="CPH2521_16.0.5.1601(EX01)",
                android_version="16",
                coloros_version="16",
                security_patch=None,
                manual_url=f"https://gauss-componentotamanual.allawnofs.com/ota/{filename}",
                auto_url=None,
                size=9000000000 + index,
                md5=digest * 32 if digest else None,
                streaming_property=None,
                raw_body={},
                packet_type="1",
            )

        def close(self):
            pass

    adapter = OPlusAdapter("oppo", branches=("A", "B"))
    monkeypatch.setattr(adapter, "_build_ota_client", lambda http: OTAClient())
    device = AdapterDevice(
        brand_id="oppo",
        codename="oppo-op56d3l1",
        marketing_name="OPPO Reno10 Pro 5G",
        model_numbers=("CPH2521",),
    )
    with OfficialMetadataHTTP() as http:
        releases = adapter.fetch_releases(device, http)

    found = {release.region_code: release for release in releases}
    assert len(releases) == len(found)
    assert found["IN"].md5_or_sha256 == "c" * 32
    if expected is None:
        assert set(found) == {"IN"}
        assert "OPlus OTA digest conflict for CPH2521 SG" in caplog.text
        assert "carrier=1 bytes=9000000000 digest=" + "a" * 32 in caplog.text
        assert "carrier=2 bytes=9000000002 digest=" + "b" * 32 in caplog.text
        assert "https://" not in caplog.text
    else:
        assert set(found) == {"SG", "IN"}
        assert found["SG"].md5_or_sha256 == expected * 32
        first_verified_index = next(i for i, digest in enumerate(digests) if digest)
        assert found["SG"].original_filename == f"package-{first_verified_index}.zip"
        assert "digest conflict" not in caplog.text
