#!/usr/bin/env python3
"""patch_dsdt_21le.py: each C-stage transform on a synthetic DSDT fragment."""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "platform/tools"))
import patch_dsdt_21le as p  # noqa: E402

SRC = """\
    External (_SB_.PC00.XHCI._PS0.PS0X, MethodObj)
    Name (_DEP, Package (0x01)
    {
        PMIC,
    })
    Device (PC00)
    {
        Method (_CRS, 0, Serialized)
        {
            Local0 = GPCL ()
            If (^MC.PM1L)
            {
                PM1L = Zero
            }
        }
    }
    If ((DVID == 0xFFFF))
    {
        DVID = Zero
    }
    Field (GNVS, AnyAcc, Lock, Preserve)
    {
        IM00,   8,
        PU2C,   8,
        PU3C,   8,
    }
    Device (PS2K)
    {
        Method (_STA, 0, NotSerialized)
        {
            Return (Zero)
        }
    }
"""


class DsdtPatch(unittest.TestCase):
    def test_stages(self):
        out = p.patch(SRC.splitlines(), max_bus=0x1F, pu2=0x0C, pu3=0x02)
        text = "\n".join(out)
        self.assertIn("External (PS0X, MethodObj)", text)
        self.assertNotIn("Name (_DEP", text)
        self.assertIn("0x02100000 /* static (was GPCL ())", text)
        self.assertNotIn("^MC.PM1L", text)
        self.assertIn("If (Zero) // was: If ((DVID == 0xFFFF))", text)
        self.assertIn("Name (PU2C, 0x0C)", text)
        self.assertIn("Name (PU3C, 0x02)", text)
        self.assertIn("Name (IM00, One)", text)
        self.assertIn("Method (XSTA,", text)
        self.assertNotIn("Method (_STA,", text)


if __name__ == "__main__":
    unittest.main()
