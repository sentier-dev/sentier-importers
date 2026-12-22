import io
import json
from pathlib import Path

import jsonschema
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sentier_importers.core.pipeline import _assemble
from sentier_importers.core.source import SourceConfig
from sentier_importers.core.types import RawData
from sentier_importers.sources.bafu.ecospold import flow_id
from sentier_importers.sources.bafu.mappings_biosphere import (
    EXCLUDED_SOURCE_NAMES,
    BafuBiosphereMappingsSource,
)

# Vendored copy of sentier-mappings/schema/randonneur-package.schema.json so tests are
# self-contained (no dependency on a sibling checkout path — CI has no such path).
_SCHEMA = Path(__file__).parent / "fixtures" / "randonneur-package.schema.json"


def _row(**overrides):
    row = {
        "source_name": "Carbon dioxide, fossil",
        "source_category": "emissions to air",
        "source_subcategory": "unspecified",
        "source_unit": "kg",
        "target_code": "08a91e70-3ddc-11dd-91be-0050c2490048",
        "target_name": "carbon dioxide, fossil",
        "target_unit": "kilogram",
        "target_categories": ["Emissions", "Emissions to air"],
        "unit_conversion": 1.0,
        "tier": "T2",
        "candidate_count": 1,
        "cf_equivalent": True,
        "target_db": "ef",
    }
    row.update(overrides)
    return row


def _raw(rows, factor_type=pa.float64()) -> RawData:
    table = pa.Table.from_pylist(
        rows,
        schema=pa.schema(
            [
                ("source_name", pa.string()),
                ("source_category", pa.string()),
                ("source_subcategory", pa.string()),
                ("source_unit", pa.string()),
                ("target_code", pa.string()),
                ("target_name", pa.string()),
                ("target_unit", pa.string()),
                ("target_categories", pa.list_(pa.string())),
                ("unit_conversion", factor_type),
                ("tier", pa.string()),
                ("candidate_count", pa.int64()),
                ("cf_equivalent", pa.bool_()),
                ("target_db", pa.string()),
            ]
        ),
    )
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return RawData(content=buffer.getvalue(), source_url="file://test")


def _transform(rows, factor_type=pa.float64()):
    source = BafuBiosphereMappingsSource(
        config=SourceConfig(
            name="biosphere",
            module="sentier_importers.sources.bafu.mappings_biosphere",
            target="sentier_mappings",
            category="bafu-2026-v1__ef-3.1",
            fetch_url="file://test",
            fetch_format="parquet",
            output_format="json",
            package_name="bafu-2026-v1__ef-3.1-biosphere",
            package_version="0.1.0",
            package_verb="replace",
        )
    )
    return source.transform(source.parse(_raw(rows, factor_type)))


def test_entry_carries_the_ef_code_as_the_payload():
    entry = _transform([_row()])[0]
    assert entry["target"]["code"] == "08a91e70-3ddc-11dd-91be-0050c2490048"
    assert entry["target"]["unit"] == "kilogram"
    assert entry["target"]["context"] == ["Emissions", "Emissions to air"]


def test_source_code_matches_the_vocab_flow_id():
    """The bridge must join to the IRI the BAFU vocab importer mints."""
    entry = _transform([_row()])[0]
    assert entry["source"]["code"] == flow_id(
        "Carbon dioxide, fossil", "emissions to air", "unspecified", "kg"
    )


def test_source_context_is_category_then_subcategory():
    entry = _transform([_row()])[0]
    assert entry["source"]["context"] == ["emissions to air", "unspecified"]


@pytest.mark.parametrize("factor", [0, -1, float("nan"), float("inf"), float("-inf")])
def test_invalid_conversion_is_refused_before_package_serialisation(factor):
    with pytest.raises(ValueError, match="kg -> kilogram, found .*expected a positive finite"):
        _transform([_row(unit_conversion=factor)])


@pytest.mark.parametrize("value,dtype", [(True, pa.bool_()), ("1", pa.string())])
def test_parquet_requires_a_numeric_conversion_column(value, dtype):
    with pytest.raises(ValueError, match=f"unit_conversion column must be numeric, found {dtype}"):
        _transform([_row(unit_conversion=value)], factor_type=dtype)


@pytest.mark.parametrize(
    "source_unit,target_unit,expected",
    [
        ("Bq", "kBq", 0.001),
        ("meter", "km", 0.001),
        ("kBq", "Bq", 1000),
        ("kWh", "MJ", 3.6),
        ("MJ", "kilowatt hour", 1 / 3.6),
        ("m2", "hectare", 0.0001),
    ],
)
@pytest.mark.parametrize("factor", [None, 1.0])
def test_missing_or_wrong_magnitude_conversion_is_refused(
    source_unit, target_unit, expected, factor
):
    with pytest.raises(ValueError) as error:
        _transform(
            [_row(source_unit=source_unit, target_unit=target_unit, unit_conversion=factor)]
        )
    assert str(error.value) == (
        f"Carbon dioxide, fossil: unit_conversion {source_unit} -> {target_unit}, "
        f"found {factor!r}; expected {expected:g}"
    )


@pytest.mark.parametrize(
    "source_unit,target_unit,factor",
    [
        ("kg", "kilogram", 1000),
        ("Becquerel", "Bq", 1000),
        ("m2a", "square meter-year", 1.0000000000001),
    ],
)
def test_same_scale_alias_refuses_a_nonidentity_factor(source_unit, target_unit, factor):
    with pytest.raises(
        ValueError, match=f"{source_unit} -> {target_unit}, found {factor}.*expected 1"
    ):
        _transform(
            [_row(source_unit=source_unit, target_unit=target_unit, unit_conversion=factor)]
        )


@pytest.mark.parametrize(
    "source_unit,target_unit,factor",
    [
        ("kg", "kBq", 5),
        ("m3", "kilogram", 0.001),
        ("kg", "kBq", None),
        ("m3", "Sm3", 1.0),
    ],
)
def test_incompatible_declared_units_are_refused(source_unit, target_unit, factor):
    with pytest.raises(ValueError) as error:
        _transform(
            [_row(source_unit=source_unit, target_unit=target_unit, unit_conversion=factor)]
        )
    assert f"{source_unit} -> {target_unit}, found " in str(error.value)
    assert "incompatible dimensions" in str(error.value)


def test_explicit_factor_survives_when_units_cannot_be_checked():
    row = _row(source_unit="unlisted unit", unit_conversion=2)
    assert _transform([row], factor_type=pa.int32())[0]["conversion_factor"] == 2


@pytest.mark.parametrize(
    "source_unit,target_unit", [("kg", "kilogram"), ("Bq", "Becquerel"), ("kWh", "kilowatt hour")]
)
@pytest.mark.parametrize("factor_type", [pa.float64(), pa.null()])
def test_genuine_unit_alias_needs_no_multiplier(source_unit, target_unit, factor_type):
    entry = _transform(
        [_row(source_unit=source_unit, target_unit=target_unit, unit_conversion=None)],
        factor_type=factor_type,
    )[0]
    assert "conversion_factor" not in entry


@pytest.mark.parametrize(
    "source_unit,target_unit,factor",
    [
        ("Bq", "kBq", 0.001),
        ("kilo Becquerel", "Bq", 1000),
        ("km", "m", 1000),
        ("kWh", "megajoule", 3.6),
        ("square meter", "ha", 0.0001),
    ],
)
def test_scaled_source_identity_and_factor_survive_package_assembly(
    source_unit, target_unit, factor
):
    rows = _transform(
        [_row(source_unit=source_unit, target_unit=target_unit, unit_conversion=factor)]
    )
    config = SourceConfig(
        name="test",
        module="test",
        target="sentier_mappings",
        category="test",
        fetch_url="file://test",
        fetch_format="parquet",
        output_format="json",
        package_name="test",
        package_version="0.1.0",
        package_verb="replace",
    )
    entry = _assemble(rows, config)["replace"][0]
    assert entry["source"]["unit"] == source_unit
    assert entry["source"]["code"] == flow_id(
        "Carbon dioxide, fossil", "emissions to air", "unspecified", source_unit
    )
    assert entry["target"]["unit"] == target_unit
    assert entry["conversion_factor"] == factor


def test_exact_matches_carry_no_comment():
    """An exact match says everything in the entry; a generic note is noise."""
    for tier in ("T1", "T2"):
        assert "comment" not in _transform([_row(tier=tier)])[0]


def test_superset_matches_warn_that_the_ef_flow_is_broader():
    entry = _transform([_row(tier="T3")])[0]
    assert entry["comment"] == (
        "the EF flow is characterised in impact categories beyond those this "
        "flow currently receives"
    )


def test_no_entry_ever_names_the_intermediate_database():
    """De-bridging removes ecoinvent from the link; it must not survive in prose."""
    entries = _transform([_row(tier=t) for t in ("T1", "T2", "T3")])
    blob = json.dumps(entries).lower()
    assert "ecoinvent" not in blob
    assert "debridge" not in blob


def test_stringified_nan_never_reaches_an_entry():
    """Regression against the agribalyse package's 1,093 `"unit": "nan"` entries."""
    rows = [_row(source_unit="nan", source_subcategory="nan", target_unit="nan")]
    entry = _transform(rows)[0]
    assert "unit" not in entry["source"]
    assert entry["source"]["context"] == ["emissions to air"]
    assert "unit" not in entry["target"]
    assert not any(
        str(v).lower() == "nan"
        for part in (entry["source"], entry["target"])
        for v in part.values()
    )


def test_nullish_target_name_is_dropped_rather_than_shipped_blank():
    entry = _transform([_row(target_name="nan")])[0]
    assert "name" not in entry["target"]


def test_clean_treats_a_real_none_value_as_nullish():
    """A missing/None parquet cell (not just the "nan" string sentinel) is nullish too."""
    entry = _transform([_row(source_unit=None, target_unit=None)])[0]
    assert "unit" not in entry["source"]
    assert "unit" not in entry["target"]


def test_row_without_a_target_code_is_dropped():
    assert _transform([_row(target_code="")]) == []


def test_non_ef_target_is_dropped():
    assert _transform([_row(target_db="ecoinvent-3.9.1-biosphere")]) == []


def test_metiram_is_withheld_regardless_of_its_upstream_target():
    # decision 2026-09-14: carbonminds pairs BAFU Metiram with EF Zineb, a
    # different dithiocarbamate fungicide (EF 3.1 has its own Metiram flow, CAS
    # 9006-42-2, which the matched package uses); shipping that row would assert a
    # factor for the wrong substance.
    assert "metiram" in EXCLUDED_SOURCE_NAMES
    rows = [_row(source_name="Metiram", target_name="zineb")]
    assert _transform(rows) == []


def test_excluded_source_names_match_is_case_insensitive():
    assert _transform([_row(source_name="METIRAM")]) == []
    assert _transform([_row(source_name="metiram")]) == []


def test_excluded_source_names_do_not_withhold_unrelated_flows():
    # a name that merely contains the excluded spelling as a substring must not
    # be withheld -- the guard matches the whole cleaned name only.
    assert len(_transform([_row(source_name="Metiram Zinc")])) == 1


def test_assembled_package_validates_against_the_randonneur_schema():
    rows = _transform([_row(), _row(source_name="Methane, fossil", tier="T3")])
    package = _assemble(
        rows,
        SourceConfig(
            name="biosphere",
            module="sentier_importers.sources.bafu.mappings_biosphere",
            target="sentier_mappings",
            category="bafu-2026-v1__ef-3.1",
            fetch_url="file://test",
            fetch_format="parquet",
            output_format="json",
            package_name="bafu-2026-v1__ef-3.1-biosphere",
            package_version="0.1.0",
            package_verb="replace",
        ),
    )
    assert package["name"] == "bafu-2026-v1__ef-3.1-biosphere"
    assert len(package["replace"]) == 2
    jsonschema.validate(package, json.loads(_SCHEMA.read_text()))
