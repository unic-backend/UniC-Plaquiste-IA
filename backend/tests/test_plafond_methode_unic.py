"""Faux plafond demandé avec la méthode UniC. Avant : calculate_materials(kind="ceiling", method="unic", 4 x 4) rendait un calcul de
CLOISON (« 16 m² de mur sur 2 faces = 32 m² développés », montants, rails) : la branche « unic » ne regardait pas l'ouvrage.
Les ratios UniC sont ceux d'un chantier de cloisons : un plafond garde ses fourrures, tiges et cornières."""
import pytest
from fastapi.testclient import TestClient

from app import calc
from app.main import app


def _names(out):
    return " ".join(q["nom"] if "nom" in q else q.get("name", "") for q in out["quantites"]).lower()


@pytest.mark.parametrize("method", ["unic", "generic"])
def test_plafond_4x4_reste_un_plafond(method):
    from app.agent import AgentSession
    from app.database import SessionLocal
    with TestClient(app), SessionLocal() as db:
        out = AgentSession(db, None, {})("calculate_materials", {"kind": "ceiling", "method": method, "length_m": 4, "width_m": 4})
        assert "plafond" in out["titre"].lower() and out["verification"]["ok"]
        names = _names(out)
        assert "fourrure" in names and "tige" in names and "montant" not in names
        assert not any("mur sur" in h for h in out["hypotheses"])             # plus de « m² de mur sur 2 faces »


def test_cloison_methode_unic_inchangee():
    from app.agent import AgentSession
    from app.database import SessionLocal
    with TestClient(app), SessionLocal() as db:
        out = AgentSession(db, None, {})("calculate_materials", {"kind": "partition", "method": "unic", "area_m2": 30, "sides": 2})
        assert "méthode unic" in out["titre"].lower()


@pytest.mark.parametrize("text, kind", [
    ("méthode unic plafond 4x4", "ceiling"),
    ("méthode unic cloison 400 x 250 cm", "partition"),
    ("moulure salon 5x4", "moulure"),
])
def test_ouvrage_lu_dans_la_phrase(text, kind):
    assert calc.detect_calc_kind(text) == kind


def test_phrase_methode_unic_plafond_donne_un_plafond():
    from app.database import SessionLocal
    from app.orchestrator import _calc_for
    with TestClient(app), SessionLocal() as db:
        assert _calc_for(db, "méthode unic plafond 4x4").kind == "ceiling"
