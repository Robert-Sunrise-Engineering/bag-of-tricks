#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Renumber the off-network (NC) manholes in invert-in flow order.

This is now a thin wrapper around ``name_manholes.py``: the invert-based NC
ordering lives there and runs on every call, so both scripts produce the
same names.  Kept so existing invocations keep working.

For the NC groups (components with no anchor, and therefore no sink to give
them a flow direction) the sensible invert-in elevations give the flow back:
water runs from the high invert to the low one, so the NC numbers roll
downhill too.

* a manhole with a sensible invert-in is ranked by that invert (high first);
* a manhole with a bogus/null invert inherits the mean of its sensible
  neighbours in the same component, when it has any;
* a manhole with no elevation information at all keeps its DFS post-order
  position (it is sorted after the elevated manholes, in DFS order).

Everything else — anchors, connected numbering, NC suffix, backup, dry-run
default — is ``name_manholes.py``'s behaviour; see that module.

Run with the ArcGIS Pro Python environment::

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" ^
        fix_nc_order.py scratch.gdb\\SewerManholes ^
        --anchor-oids 56,57 --report nc_preview.csv --apply
"""

from __future__ import annotations

import sys

import name_manholes as nm


if __name__ == "__main__":
    try:
        sys.exit(nm.main())
    except Exception as exc:  # noqa: BLE001 - last-resort clean exit
        sys.exit(nm.report_error(exc))
