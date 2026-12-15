"""Settings above the recommendation: kept, reported with evidence, never lowered by a sized plan."""

from __future__ import annotations

from _tune_fakes import STOCK_FILES, FakeBox

from pyfsr.cli.appliance import tune, tune_above


def test_is_above_needs_every_part_at_least_and_one_higher():
    assert tune_above.is_above("48", "24")
    assert tune_above.is_above("20,16", "20,14")
    assert not tune_above.is_above("24", "24")
    assert not tune_above.is_above("20,10", "18,14")  # mixed: not above
    assert not tune_above.is_above("ParallelGC", "G1GC")  # not a number
    assert tune_above.is_above("8GB", "7680MB")


def test_php_note_cites_the_measured_runs_and_ram():
    n = tune_above.note("php.max_children", "48", "24")
    assert "5.6%" in n["evidence"] and "e92-16v-php48-ui-*" in n["evidence"]
    assert "90 MB" in n["cost"] and "24 above" in n["cost"]
    assert n["text"].startswith("php.max_children 48, recommended 24:")


def test_setting_with_no_measurement_says_so_and_invents_no_harm():
    n = tune_above.note("celery.autoscale", "32,16", "20,16")
    assert n["evidence"] == "no measurement shows a benefit above 20,16"
    assert "202 MB" in n["cost"]
    m = tune_above.note("tomcat.xmx", "8192M", "4096M")
    assert m["cost"] == "up to 4.0 GB more RAM reserved"


def test_sized_plan_never_lowers_and_reports_the_value_above():
    files = dict(STOCK_FILES)
    files["/etc/php-fpm.d/cyops-api.conf"] = files["/etc/php-fpm.d/cyops-api.conf"].replace(
        "max_children = 20", "max_children = 48"
    )
    state = tune.read_state(FakeBox(files))
    table = {"php.max_children": ("24", "sized"), "celery.autoscale": ("20,16", "sized")}
    plan = tune.build_plan(state, "sized", table=table, raise_only=True)
    assert [c.key for c in plan.changes] == ["celery.autoscale"]  # 18,14 -> 20,16: a raise
    assert [a["key"] for a in plan.above] == ["php.max_children"]
    assert "above the recommendation" in tune.render_plan(plan, dry_run=True)
    # A profile plan (tune profile) still lowers as asked.
    assert sorted(c.key for c in tune.build_plan(state, "sized", table=table).changes) == sorted(table)


def test_show_lists_settings_above_stock():
    files = dict(STOCK_FILES)
    files["/etc/php-fpm.d/cyops-api.conf"] = files["/etc/php-fpm.d/cyops-api.conf"].replace(
        "max_children = 20", "max_children = 48"
    )
    state = tune.read_state(FakeBox(files))
    keys = [r["key"] for r in tune.above_stock(state)]
    assert "php.max_children" in keys and "celery.autoscale" not in keys  # 18,14 is below stock 20,16
    assert "above the standard install's stock values" in tune.render_show(state)
