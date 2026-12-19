from pathlib import Path

from scripts.icloud_offload_work import (
    decode_surrogate_pairs,
    inventory_cloud_relpath,
    repair_mojibake_basename,
)


def test_decode_surrogate_pairs_nmz():
    raw = "work/a/2022-02-01_От \udcd0\udc9dМЗ_Литвинчук/КС ВРУ-3.rar"
    fixed = decode_surrogate_pairs(raw)
    assert "От НМЗ_Литвинчук" in fixed
    assert "\udcd0" not in fixed


def test_decode_surrogate_pairs_tof():
    raw = "x/ТОФ/Т\udcd0\udc9eФ/y.pdf"
    assert decode_surrogate_pairs(raw) == "x/ТОФ/ТОФ/y.pdf"


def test_repair_mojibake_basename_number():
    name = "╨Я╤А╨╕╨╗╨╛╨╢╨╡╨╜╨╕╨╡_тДЦ_8_╨д╨╛╤А╨╝╨░._╨Р╨║╤В.pdf"
    assert repair_mojibake_basename(name) == "Приложение_№_8.pdf"


def test_inventory_cloud_relpath_surrogate():
    rel = "x/\udcd0\udc9dМЗ/file.txt"
    assert inventory_cloud_relpath(rel) == "x/НМЗ/file.txt"


def test_inventory_cloud_relpath_mojibake_dir(tmp_path: Path):
    rel = (
        "Ultimatec/Архив (1)/"
        "╨Я╤А╨╕╨╗╨╛╨╢╨╡╨╜╨╕╨╡_тДЦ_11_╨д╨╛╤А╨╝╨░.pdf"
    )
    cloud = inventory_cloud_relpath(rel)
    assert cloud.endswith("Приложение_№_11.pdf")
    assert "╨" not in cloud