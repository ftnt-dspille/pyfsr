"""Build a dashboard from widget names, finding out first what each widget needs.

The workflow:

1. ``client.widgets.list(installed=True)``: which widgets the box has.
2. ``client.widgets.config_fields(name)``: the settings a widget's edit form asks for, and which
   are required. A tile placed without its required settings shows empty or a template placeholder.
3. ``client.dashboards.configured_tiles(name)``: tiles of that widget already configured on the box,
   to copy (``config_from=True``) or to read real values from.
4. ``client.dashboards.plan(...)``: a dry run. It prints a wireframe and lists every tile still
   missing a required setting. Nothing is written.
5. ``client.dashboards.build(..., strict=True)``: saves only when the plan is clean.
6. ``client.dashboards.layout(name).wireframe()``: read back what was saved.

Row layouts are the layout editor's Structure buttons: ``one-column``, ``two-columns``,
``three-columns``, ``four-columns``, ``narrow-left`` (25/75), ``narrow-right`` (75/25), and
``split-left`` / ``split-right`` (25/75 and 75/25 with the narrow pane collapsible).

Usage:
    python examples/dashboard_builder_walkthrough.py                  # offline: every layout as a wireframe
    python examples/dashboard_builder_walkthrough.py --instance <alias> \\
        --widget systemOverview --widget recordDistribution --widget insightCards
    ... --build "My dashboard"            # also save it (refuses while a tile lacks a setting)
    ... --build "My dashboard" --replace  # rewrite an existing dashboard's rows

``--instance`` is an alias from ``~/.pyfsr/instances.toml``.

Example output (live, three widgets, before configuring):

    systemOverview 1.0.0  pages: Dashboard  required: systemOverviewType, systemMonitoringType, memoryType
      configured on this box: 4 tile(s), e.g. on 'System Health Status'
    recordDistribution 1.0.5  pages: Dashboard, Reports  required: title, resource, pickListField, ...
      configured on this box: 3 tile(s), e.g. on 'Asset Overview'
    insightCards 1.0.0  pages: Dashboard, View Panel, ...  required: (none)
    speedometer 1.1.0  pages: View Panel  required: title, resource, picklistField, picklistValue
      not a dashboard widget: skipped

    Plan with no settings: 2 tile(s) need settings
      row 1 col 1 systemOverview-1.0.0: systemOverviewType, systemMonitoringType, memoryType
      ...
    Plan copying settings from configured tiles: ready
"""

from __future__ import annotations

import argparse

from pyfsr.layout import ROW_LAYOUTS, Layout, rows_from_layout


def offline_tour() -> None:
    """Every row layout, drawn as the wireframe ``build`` would save."""
    rows = []
    for name, spec in ROW_LAYOUTS.items():
        tiles = [
            {"type": f"widget{i + 1}-1.0.0", "config": {"title": f"{name} #{i + 1}"}}
            for i in range(len(spec["styles"]))
        ]
        rows += rows_from_layout(name, tiles)
    print(Layout({"rows": rows}).wireframe(width=80))


def live_tour(alias: str, widgets: list[str], layout: str, build: str | None, replace: bool) -> None:
    from pyfsr.instances import InstanceRegistry

    client = InstanceRegistry.load().client(alias)

    installed = {w.name for w in client.widgets.list(installed=True)}
    print(f"{len(installed)} widgets installed\n")

    # Steps 2 and 3: what each widget needs, and where it is already configured.
    picks = []
    for name in widgets:
        if name not in installed:
            print(f"{name}: not installed, skipped")
            continue
        spec = client.widgets.config_fields(name)
        pages = ", ".join(spec.pages) or "?"
        print(f"{name} {spec.version}  pages: {pages}  required: {', '.join(spec.required) or '(none)'}")
        if spec.pages and "Dashboard" not in spec.pages:
            print("  not a dashboard widget: skipped")
            continue
        examples = client.dashboards.configured_tiles(name, exclude=build)
        if examples:
            print(f"  configured on this box: {len(examples)} tile(s), e.g. on {examples[0].record!r}")
        elif spec.required:
            print("  no configured tile to copy: pass config={...} with the required settings")
        picks.append({"widget": name, "config_from": True} if spec.required and examples else {"widget": name})

    # Step 4: dry runs.
    bare = client.dashboards.plan([p["widget"] for p in picks], layout=layout, name=build)
    print(f"\nPlan with no settings: {len(bare.needs_config)} tile(s) need settings")
    for t in bare.needs_config:
        print(f"  row {t.row} col {t.column} {t.type}: {', '.join(t.missing)}")

    plan = client.dashboards.plan(picks, layout=layout, name=build)
    print("\nPlan copying settings from configured tiles:", "ready" if plan.ready else "still missing settings")
    for t in plan.needs_config:
        print(f"  row {t.row} col {t.column} {t.type}: {', '.join(t.missing)}")
    print(plan.wireframe)

    # Steps 5 and 6: save, then read back.
    if build and not plan.ready:
        print(f"\nnot saving {build!r}: give the settings above with config={{...}}, then run again")
    elif build:
        saved = client.dashboards.build(
            build, picks, layout=layout, strict=True, if_exists="replace" if replace else "error"
        )
        print(f"\nsaved {build!r} ({saved.uuid}); stored layout:")
        print(client.dashboards.layout(saved.uuid).wireframe())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--instance", help="pyfsr instance alias; omit for the offline tour only")
    ap.add_argument("--widget", action="append", default=[], help="widget name (repeat)")
    ap.add_argument("--layout", default="two-columns", help="row layout (see the module docstring)")
    ap.add_argument("--build", metavar="NAME", help="save the dashboard under this name")
    ap.add_argument("--replace", action="store_true", help="rewrite an existing dashboard's rows")
    args = ap.parse_args()

    offline_tour()
    if args.instance:
        print()
        live_tour(args.instance, args.widget, args.layout, args.build, args.replace)


if __name__ == "__main__":
    main()
