from __future__ import annotations

import pytest

from feeder_station.domain import firmware as fw
from tests.firmware_images import (
    MB,
    NEW_LAYOUT,
    OLD_LAYOUT,
    app_image,
    bootloader_image,
    nvs_image,
    package_zip,
    partition_table,
)

# ---- partition tables and app images -------------------------------------------


def test_a_partition_table_reads_back_as_written() -> None:
    table = fw.parse_partition_table(partition_table(NEW_LAYOUT))
    assert table is not None
    assert [(p.name, p.offset, p.size, p.is_data) for p in table] == [
        ("nvs", 0x9000, 0x6000, True),
        ("phy_init", 0xF000, 0x1000, True),
        ("nvs_tgt", 0x10000, 0x10000, True),
        ("factory", 0x20000, 0x1E0000, False),
    ]
    assert [p.name for p in fw.memory(table)] == ["nvs", "phy_init", "nvs_tgt"]
    app = fw.app_partition(table)
    assert app is not None and app.offset == 0x20000


def test_erased_or_foreign_flash_is_no_table() -> None:
    assert fw.parse_partition_table(b"\xff" * 0xC00) is None
    assert fw.parse_partition_table(b"\x12\x34" + b"\x00" * 0xBFE) is None


def test_the_app_description_says_which_firmware_it_is() -> None:
    info = fw.parse_app_info(app_image("v0.2.0-rc11")[: fw.APP_HEAD_SIZE])
    assert info is not None
    assert (info.version, info.project, info.idf_version) == ("v0.2.0-rc11", "CICG", "v6.0.1")
    assert info.built == "Dec  9 2026 21:02:00"
    assert fw.parse_app_info(b"\xff" * fw.APP_HEAD_SIZE) is None


def test_the_node_id_comes_from_the_mac_as_the_firmware_takes_it() -> None:
    assert fw.node_id_from_mac(bytes.fromhex("a842e3119ab4")) == 0x9AB4
    # 00:05 is below 0x0010: the firmware falls back to bytes 3 and 5.
    assert fw.node_id_from_mac(bytes.fromhex("a842e3200005")) == 0x2005
    assert fw.node_id_from_mac(bytes.fromhex("a842e3000005")) == 0x1005
    assert fw.mac_text(bytes.fromhex("a842e3119ab4")) == "a8:42:e3:11:9a:b4"
    assert fw.parse_mac("A8:42:E3:11:9A:B4") == bytes.fromhex("a842e3119ab4")
    with pytest.raises(fw.FirmwareError):
        fw.parse_mac("a8:42")


# ---- packages ---------------------------------------------------------------------


def test_a_package_reads_with_its_layout_and_version() -> None:
    package = fw.read_package(package_zip(version="0.2.0-rc12", min_station="0.2.0-rc12"))
    assert (package.kind, package.version, package.min_station, package.baud) == (
        "trap",
        "0.2.0-rc12",
        "0.2.0-rc12",
        115200,
    )
    assert [(image.name, image.offset) for image in package.images] == [
        ("bootloader.bin", 0x1000),
        ("partitions.bin", 0x8000),
        ("firmware.bin", 0x20000),
    ]
    assert package.app is not None and package.app.version == "v0.2.0-rc12"
    assert fw.asset_name(package.kind, package.version) == "FirmwareTrampa-0.2.0-rc12.zip"


@pytest.mark.parametrize(
    ("raw", "says"),
    [
        (b"not a zip", "No es un .zip"),
        (package_zip(bad_sha="firmware.bin"), "SHA-256"),
        (package_zip(manifest_changes={"chip": "ESP32-S3"}), "ESP32-S3"),
        (package_zip(manifest_changes={"format": 2}), "más nuevo"),
        (package_zip(manifest_changes={"kind": "reader"}), "desconocido"),
        (package_zip(app=app_image(chip_id=9)), "no es una imagen para ESP32"),
    ],
)
def test_a_damaged_or_foreign_package_is_refused(raw: bytes, says: str) -> None:
    with pytest.raises(fw.FirmwareError, match=says):
        fw.read_package(raw)


def test_a_package_that_writes_over_its_own_memory_is_refused() -> None:
    # An "app" at 0x10000 with nvs_tgt there too.
    images = (
        ("bootloader.bin", 0x1000, bootloader_image()),
        ("partitions.bin", 0x8000, partition_table(NEW_LAYOUT)),
        ("firmware.bin", 0x20000, app_image()),
        ("extra.bin", 0x10000, b"\x00" * 16),
    )
    with pytest.raises(fw.FirmwareError):
        fw.read_package(package_zip(images=images))


def test_a_bootloader_running_into_the_table_is_refused() -> None:
    images = (
        ("bootloader.bin", 0x1000, bootloader_image(size=0x7400)),
        ("partitions.bin", 0x8000, partition_table(NEW_LAYOUT)),
        ("firmware.bin", 0x20000, app_image()),
    )
    with pytest.raises(fw.FirmwareError, match="se pisan"):
        fw.read_package(package_zip(images=images))


def test_min_station_decides_whether_this_station_offers_it() -> None:
    package = fw.read_package(package_zip(min_station="0.3.0"))
    assert not package.runs_on("0.2.0-rc12")
    assert package.runs_on("0.3.0")
    bench = fw.read_package(package_zip(min_station=""))
    assert bench.runs_on("0.2.0-rc12")


# ---- the plan: memory is never written --------------------------------------------


def test_from_the_old_layout_the_board_keeps_nvs_and_phy_init() -> None:
    package = fw.read_package(package_zip())
    current = fw.parse_partition_table(partition_table(OLD_LAYOUT))
    plan = fw.plan_update(package, current, 2 * MB)
    assert [p.name for p in plan.keep] == ["nvs", "phy_init"]
    assert plan.new_layout and not plan.blank


def test_on_the_new_layout_the_list_partition_is_kept_too() -> None:
    package = fw.read_package(package_zip())
    current = fw.parse_partition_table(partition_table(NEW_LAYOUT))
    plan = fw.plan_update(package, current, 2 * MB)
    assert [p.name for p in plan.keep] == ["nvs", "phy_init", "nvs_tgt"]
    assert not plan.new_layout


def test_a_package_that_would_move_the_boards_memory_is_refused() -> None:
    moved = (
        ("nvs", 1, 0x02, 0x9000, 0x5000),  # shrinks nvs
        ("phy_init", 1, 0x01, 0xF000, 0x1000),
        ("factory", 0, 0x00, 0x20000, 0x100000),
    )
    package = fw.read_package(package_zip(layout=moved))
    current = fw.parse_partition_table(partition_table(OLD_LAYOUT))
    with pytest.raises(fw.FirmwareError, match="movería la memoria 'nvs'"):
        fw.plan_update(package, current, 2 * MB)


def test_a_newer_board_is_not_taken_back_to_a_layout_without_its_list() -> None:
    old_package = fw.read_package(package_zip(layout=OLD_LAYOUT, version="0.2.0-rc11"))
    current = fw.parse_partition_table(partition_table(NEW_LAYOUT))
    with pytest.raises(fw.FirmwareError, match="nvs_tgt"):
        fw.plan_update(old_package, current, 2 * MB)


def test_a_blank_board_has_nothing_to_keep() -> None:
    plan = fw.plan_update(fw.read_package(package_zip()), None, 2 * MB)
    assert plan.blank and plan.keep == ()


def test_a_board_with_too_little_flash_is_refused() -> None:
    with pytest.raises(fw.FirmwareError, match="1 MB"):
        fw.plan_update(fw.read_package(package_zip()), None, 1 * MB)


def test_asset_names_say_kind_and_version() -> None:
    assert fw.kind_for_asset("FirmwareGateway-0.3.0.zip") == "gateway"
    assert fw.asset_version("FirmwareTrampa-0.3.0-rc1.zip") == "0.3.0-rc1"
    assert fw.kind_for_asset("EstacionCICG-0.3.0-Linux-Portable") is None


# ---- trap or gateway ----------------------------------------------------------------

# The first 320 bytes of an NVS partition made by ESP-IDF's own
# nvs_partition_gen.py (esp-idf-nvs-partition-gen) from: namespace
# nvs.net80211 (opmode u8), namespace hello (boot u16), namespace trapstate
# (state, maint u8; rel u16). The rest of the 24 KB is erased (0xFF).
ESP_IDF_NVS = bytes.fromhex(
    "feffffff00000000feffffffffffffffffffffffffffffffffffffff842dbab9aaaaffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffff000101ff71d3af046e76732e6e657438"
    "303231310000000001ffffffffffffff010101ffde053cdd6f706d6f646500000000000000000000"
    "02ffffffffffffff000101ff62688e7c68656c6c6f000000000000000000000002ffffffffffffff"
    "020201fffb959f4e626f6f740000000000000000000000001100ffffffffffff000101ffa598c173"
    "7472617073746174650000000000000003ffffffffffffff030101fff1846f547374617465000000"
    "000000000000000001ffffffffffffff030101ff33f4f3a96d61696e740000000000000000000000"
    "00ffffffffffffff030201ff24c5d8be72656c000000000000000000000000006000ffffffffffff"
) + b"\xff" * (0x6000 - 320)

TRAP_MAC = bytes.fromhex("a842e3119ab4")
GATEWAY_MAC = bytes.fromhex("a842e3a9ce2c")


def test_nvs_namespaces_are_read_from_esp_idfs_own_format() -> None:
    assert fw.nvs_namespaces(ESP_IDF_NVS) == {"nvs.net80211", "hello", "trapstate"}
    assert fw.nvs_namespaces(nvs_image(["nvs.net80211", "capture"])) == {"nvs.net80211", "capture"}


def test_what_is_not_nvs_holds_no_namespaces() -> None:
    assert fw.nvs_namespaces(b"\xff" * 0x6000) == frozenset()
    assert fw.nvs_namespaces(bytes(range(256)) * 96) == frozenset()
    assert fw.nvs_namespaces(b"") == frozenset()


def test_the_default_nvs_is_found_in_either_layout() -> None:
    for layout in (OLD_LAYOUT, NEW_LAYOUT):
        table = fw.parse_partition_table(partition_table(layout))
        nvs = fw.default_nvs(table)
        assert nvs is not None and (nvs.name, nvs.offset) == ("nvs", 0x9000)
    assert fw.default_nvs(None) is None


def _app(project: str) -> fw.AppInfo:
    return fw.AppInfo(version="v0.2.0-rc12", project=project, built="", idf_version="v6.0.1")


def test_what_a_board_is_from_the_strongest_evidence_it_gives() -> None:
    rc11 = _app("CICG")
    trap_memory = frozenset({"nvs.net80211", "hello"})
    gateway_memory = frozenset({"nvs.net80211"})
    # Its own header, from 0.2.0-rc12 on, over anything else.
    kind = fw.board_kind(_app("CICG-gateway"), trap_memory, mac=TRAP_MAC)
    assert kind == fw.BoardKind("gateway", "su firmware es el de gateway")
    assert fw.board_kind(_app("CICG-trampa"), None, mac=GATEWAY_MAC).kind == "trap"
    # A MAC this station updated as its gateway.
    kind = fw.board_kind(rc11, trap_memory, mac=GATEWAY_MAC, gateway_macs=frozenset({GATEWAY_MAC}))
    assert kind.kind == "gateway"
    # A trap's data in its memory, or a trap the station has heard.
    assert fw.board_kind(rc11, trap_memory, mac=TRAP_MAC).kind == "trap"
    assert fw.board_kind(rc11, gateway_memory, mac=TRAP_MAC, known_trap=True).kind == "trap"
    # Nothing to go on: rc11's gateway, or a board without the CICG's firmware.
    assert fw.board_kind(rc11, gateway_memory, mac=GATEWAY_MAC).kind is None
    assert fw.board_kind(None, None, mac=GATEWAY_MAC) == fw.BoardKind(
        None, "no tiene firmware del CICG"
    )


def test_an_update_lists_the_memory_its_table_adds() -> None:
    package = fw.read_package(package_zip())
    table = fw.parse_partition_table(partition_table(OLD_LAYOUT))
    plan = fw.plan_update(package, table, 2 * MB)
    assert [p.name for p in plan.keep] == ["nvs", "phy_init"]
    assert [p.name for p in plan.added] == ["nvs_tgt"]
    table = fw.parse_partition_table(partition_table(NEW_LAYOUT))
    assert fw.plan_update(package, table, 2 * MB).added == ()
