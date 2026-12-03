"""Waste collection schedules published on rdf.pl.

RDF Sp. z o.o. collects waste for a number of gminas in Mazowsze and hosts each
one's yearly schedule PDFs on its WordPress site. The sheets are drawn up by the
gminas themselves, so they share no single format: each gmina listed here comes
with the reading of its own sheet, and with the rejony (or the property types,
for a gmina that splits its schedule that way) its files cover.

The PDF is found through the site's public WordPress REST API rather than a
hardcoded attachment id, so next year's file is picked up without a change here.
"""

import datetime
import re
from dataclasses import dataclass
from typing import Any, ClassVar, final

from waste_collection_schedule import field_terms, lookups, response_shape
from waste_collection_schedule import waste_types as wt
from waste_collection_schedule.base_source import BaseSource
from waste_collection_schedule.config_params import cascading_select
from waste_collection_schedule.exceptions import (
    SourceArgumentNotFound,
    SourceArgumentNotFoundWithSuggestions,
)
from waste_collection_schedule.parsers import PdfWordLayoutParser
from waste_collection_schedule.preprocessors import (
    Compose,
    GridBlock,
    PdfRoundMonthGrid,
)
from waste_collection_schedule.regions import region
from waste_collection_schedule.retrievers import Lookup, LookupChainRetriever
from waste_collection_schedule.transformers import ICSTransformer

_MEDIA_API = "https://rdf.pl/wp-json/wp/v2/media"

# The rounds, as the gminas name them. Each sheet's own spelling is mapped onto
# one of these by its grid's ``labels``; these are what reach the transformer.
MIXED = "Zmieszane"
METAL_PLASTIC = "Metale i tworzywa sztuczne"
PLASTIC_METAL = "Tworzywa sztuczne i metale"
PAPER = "Papier"
GLASS = "Szkło"
BIO = "Bioodpady"
ASH = "Popiół"
BULKY = "Gabaryty"
ELECTRONICS = "Elektroodpady"
BULKY_ELECTRONICS = "Gabaryty i elektro"
ELECTRONICS_BULKY = "Elektroodpady, gabaryty"
TYRES = "Opony"
TEXTILES = "Tekstylia"


@dataclass(frozen=True)
class _District:
    """One choice of the district dropdown: a schedule file and its block."""

    file: str
    """The PDF's title on rdf.pl, without its year."""

    covers: str
    """Who the schedule is for, as the sheet prints it."""

    block: int = 0
    """Which block of the file's table, for a file printing several rejony."""


@dataclass(frozen=True)
class _Gmina:
    grid: PdfRoundMonthGrid
    districts: dict[str, _District]


# Brańszczyk prints all five rejony in one table. Its month heading is part of a
# page image, and its long cells wrap onto a second line.
_BRANSZCZYK = _Gmina(
    grid=PdfRoundMonthGrid(
        labels={
            "zmieszane": MIXED,
            # A two-line label is named by its first line, the one level with
            # the row's days ("metale i tworzywa" above "sztuczne").
            "metale i tworzywa": METAL_PLASTIC,
            "papier": PAPER,
            "szkło": GLASS,
            "bioodpady": BIO,
            "popiół": ASH,
            "gabaryty i elektro": BULKY_ELECTRONICS,
            "tekstylia": TEXTILES,
        },
        block_start=MIXED,
        year_pattern=r"(20\d{2})\s*ROK",
        measure_columns=True,
        row_bands=True,
        # The labels sit between the rejon's town list and the first month.
        label_x=(100.0, 175.0),
    ),
    districts={
        "Rejon 1": _District(
            "Brańszczyk",
            "Nowe Budy, Nowy Brańszczyk, Przyjmy, Stare Budy, Tuchlin, Udrzyn",
            0,
        ),
        "Rejon 2": _District(
            "Brańszczyk", "Dudowizna, Poręba-Kocęby, Poręba-Średnia, Udrzynek", 1
        ),
        "Rejon 3": _District(
            "Brańszczyk",
            "Białebłoto-Kobyla, Białebłoto-Kurza, Białebłoto-Stara Wieś, "
            "Dalekie-Tartak, Nowa Wieś",
            2,
        ),
        "Rejon 4": _District("Brańszczyk", "Brańszczyk, Turzyn", 3),
        "Rejon 5": _District(
            "Brańszczyk", "Budykierz, Knurowiec, Niemiry, Ojcowizna, Trzcianka", 4
        ),
    },
)

# Różan publishes a file per rejon and per property type. The sheets print no
# year anywhere; it is only in the file's title.
_ROZAN = _Gmina(
    grid=PdfRoundMonthGrid(
        labels={
            "Zmieszane": MIXED,
            "Metale i tworzywa sztuczne": METAL_PLASTIC,
            "Metale i tworzywa": METAL_PLASTIC,
            "sztuczne": METAL_PLASTIC,
            "Papier": PAPER,
            "Szkło": GLASS,
            "Bio": BIO,
        },
        block_start=MIXED,
        roman_months=True,
    ),
    districts={
        "Rejon I": _District(
            "Różan_rejon_1",
            "Chełsty, Chrzczonki, Dąbrówka, Kaszewiec, Paulinowo, Dzbądz, "
            "Mroczki-Rębiszewo; Różan, ulice: Królowej Marysieńki, Prosta, Długa, "
            "Anny Jagiellonki, Zygmunta Starego, Jagiellonów, Zygmunta Augusta, "
            "Barbary Radziwiłówny",
        ),
        "Rejon II": _District(
            "Różan_rejon_2",
            "Różan, ulice: Lazurowa, Słoneczna, Cmentarna, Rolna, Nowa, Gdańska, "
            "Mostowa, Sienkiewicza, Grafitowa, Zjazd, Kilińskiego, Mickiewicza, "
            "Słowackiego, Panny Marii, Lwowska, Przechodnia, Nadnarwiańska, "
            "3 Maja, Lipowskiego, Pogodna, Tęczowa, Marzanny, Fortowa, Hallera, "
            "Wileńska, Plac Obrońców Różana",
        ),
        "Rejon III": _District(
            "Różan_rejon_3",
            "Różan, ulice: Warszawska, Ostrowska, Dolna, Leśna, Polna, "
            "Bursztynowa, Diamentowa, Perłowa, Poniatowskiego, Uklei, "
            "Przemysłowa, Handlowa, Królowej Bony, Królowej Jadwigi, Witosa, "
            "Gnatowskiego, Kościuszki, Spokojna, Parkowa, Targowa, Kwiatowa, "
            "Szkolna, Kopernika, Szmaragdowa, Agatowa, Rubinowa, Topazowa, "
            "Czysta, Skłodowskiej-Curie, Opalowa, Różana, Konwaliowa, Lawendowa, "
            "Daliowa",
        ),
        "Rejon IV": _District(
            "Różan_rejon_4",
            "Dyszobaba, Miłony, Podborze, Prycanowo, Szygi, Załęże-Sędzięta, "
            "Załęże-Eliasze, Załęże-Wielkie, Załęże-Gartki, Załuzie, "
            "Zawady-Ponikiew",
        ),
        "Firmy": _District("Różan_Firmy", "firmy z terenu gminy"),
        "Szkoły i przedszkola": _District(
            "Różan_szkoły", "szkoły i przedszkola z terenu gminy"
        ),
        "Zabudowa wielolokalowa": _District(
            "Różan_wielolokalowa", "zabudowa wielolokalowa z terenu gminy"
        ),
    },
)

# Rząśnik publishes a file per rejon. Its cells separate the days with a
# semicolon ("11;22"), and the sheet's other dates (payment deadlines) carry the
# year too, so the year is read from the title line only.
_RZASNIK = _Gmina(
    grid=PdfRoundMonthGrid(
        labels={
            "Zmieszane": MIXED,
            "Metale i tworzywa sztuczne": METAL_PLASTIC,
            "Papier": PAPER,
            "Szkło": GLASS,
            "Bio": BIO,
            "Gabaryt": BULKY,
            "Elektro": ELECTRONICS,
            "Opony": TYRES,
        },
        block_start=MIXED,
        year_pattern=r"GMINA RZĄŚNIK (20\d\d)",
        roman_months=True,
    ),
    districts={
        "Rejon I": _District("Rząśnik_rejon_1", "Rząśnik, Janowo, Józefowo, Gołystok"),
        "Rejon II": _District(
            "Rząśnik_rejon_2",
            "Grodzicznio, Nury, Nowa Wieś, Stary Lubiel, Nowy Lubiel, "
            "Wólka Wojciechówek, Wólka Lubelska, Wola Polewna, Wincentowo, "
            "Rogóźno, Plewica, Ostrówek, Osiny, Grądy Polewne, Bielino",
        ),
        "Rejon III": _District(
            "Rząśnik_rejon_3",
            "Komorowo, Nowe Wielątki, Wielątki, Wólka Folwark, Wielątki Folwark, "
            "Wólka Przekory, Dąbrowa, Porządzie, Ochódno",
        ),
        "Trudne miejsca": _District(
            "Rząśnik_trudne miejsca",
            "Bielino, Plewica, Nowy Lubiel, Rogóźno, Wólka Wojciechówek, "
            "Wincentowo, Nowa Wieś, Nury",
        ),
    },
)

# Siennica publishes a file per rejon. Rejon S-IV (multi-family housing) prints
# one merged cell across six rounds, which the grid reader cannot attribute to
# its rows, so it is not offered.
_SIENNICA = _Gmina(
    grid=PdfRoundMonthGrid(
        labels={
            "zmieszane": MIXED,
            "bio": BIO,
            "popiół": ASH,
            "tworzywa sztuczne i metale": PLASTIC_METAL,
            "papier": PAPER,
            "szkło": GLASS,
            "elektroodpady, gabaryty": ELECTRONICS_BULKY,
            # "opony (4 szt. od mieszkańca" above "rocznie)"
            "opony (4 szt. od mieszkańca": TYRES,
            "rocznie)": TYRES,
        },
        block_start=MIXED,
        year_pattern=r"(?m)^(20\d\d)$",
    ),
    districts={
        "Rejon S-I": _District("Siennica_rejon_S1", "Siennica I, II, III, Gągolina"),
        "Rejon S-II": _District(
            "Siennica_rejon_S2",
            "Nowa Pogorzel, Pogorzel, Grzebowilk, Julianów, Dąbrowa, "
            "Nowe Zalesie, Borówek, Chełst, Nowodwór, Zalesie, Lasomin, Bestwiny, "
            "Boża Wola, Łękawica, Budy Łękawickie, Strugi Krzywickie, Krzywica, "
            "Wojciechówka, Kośminy",
        ),
        "Rejon S-III": _District(
            "Siennica_rejon_S3",
            "Wólka Dłużewska, Dłużew, Majdan, Nowy Starogród, Starogród, Ptaki, "
            "Kulki, Drożdżówka, Dzielnik, Żakówek, Żaków, Nowodzielnik, "
            "Świętochy, Nowy Zglechów, Siodło, Swoboda, Zglechów, Kąty",
        ),
    },
)

_GMINAS: dict[str, _Gmina] = {
    "Brańszczyk": _BRANSZCZYK,
    "Różan": _ROZAN,
    "Rząśnik": _RZASNIK,
    "Siennica": _SIENNICA,
}


def _gmina(**params: Any) -> _Gmina:
    """The configured gmina, or a not-found error listing the gminas."""
    return lookups.resolve(
        _GMINAS,
        str(params.get("municipality") or "").strip(),
        argument="municipality",
        normalize=lookups.normalize_loose,
    )


def _district(**params: Any) -> _District:
    """The configured district of the configured gmina."""
    return lookups.resolve(
        _gmina(**params).districts,
        str(params.get("district") or "").strip(),
        argument="district",
        normalize=lookups.normalize_loose,
    )


def _search(**params: Any) -> dict[str, Any]:
    """Ask the WordPress media API for the district's PDFs, newest first."""
    return {
        "search": _district(**params).file.replace("_", " "),
        "mime_type": "application/pdf",
        "orderby": "date",
        "order": "desc",
        "per_page": 50,
        "_fields": "id,title,source_url",
    }


_TITLE_YEAR = re.compile(r"^(?P<name>.*?)\s*(?P<year>20\d\d)(?:\s*pdf)?$")


def _pdf_url(response: Any, *_keys: Any, **params: Any) -> str:
    """This year's PDF whose title, less its year, is exactly the district's file.

    The whole title is compared, not a prefix, so "rejon 1" cannot pick up a
    gmina's "rejon 10". Only this year's file is used: several sheets print no
    year of their own, so last year's file would be read as this year's.
    """
    district = _district(**params)
    wanted = lookups.normalize_loose(district.file)
    year = datetime.date.today().year
    attachments = response.json()
    titles = [a.get("title", {}).get("rendered", "") for a in attachments]
    for attachment, title in zip(attachments, titles, strict=True):
        match = _TITLE_YEAR.match(lookups.normalize_loose(title))
        if (
            match
            and match["name"] == wanted
            and int(match["year"]) == year
            and attachment.get("source_url")
        ):
            return str(attachment["source_url"])
    raise SourceArgumentNotFound(
        "district",
        f"{district.file} {year} (not published on rdf.pl yet; found: "
        f"{', '.join(titles) or 'nothing'})",
    )


def _rows(
    blocks: list[GridBlock], source: "BaseSource | None" = None
) -> list[tuple[datetime.date, str]]:
    """The configured district's block of the table."""
    params = source.params if source else {}
    gmina, district = _gmina(**params), _district(**params)
    # A file printing several rejony must still print as many as are listed
    # here; otherwise a renumbering would silently hand a district its
    # neighbour's schedule.
    expected = sum(d.file == district.file for d in gmina.districts.values())
    response_shape.expect(
        expected == 1 or len(blocks) == expected,
        source_name=response_shape.source_name(source),
        detail=(
            f"{district.file}: {len(blocks)} rejon blocks in the PDF, "
            f"{expected} expected"
        ),
    )
    response_shape.expect(
        district.block < len(blocks),
        source_name=response_shape.source_name(source),
        detail=f"{district.file}: no block {district.block + 1} in the PDF",
    )
    return blocks[district.block].rows


def _grid(layouts: Any, source: "BaseSource | None" = None) -> list[GridBlock]:
    """Read the table with the configured gmina's own grid."""
    return _gmina(**(source.params if source else {})).grid(layouts, source)


@final
class Source(BaseSource):
    TITLE = "RDF Sp. z o.o."
    DESCRIPTION = (
        "Waste collection schedules for the gminas served by RDF Sp. z o.o. "
        "(Mazowsze, Poland), published as yearly PDFs on rdf.pl."
    )
    URL = "https://rdf.pl"
    COUNTRY = "pl"
    SOURCE_CODEOWNERS: ClassVar[list] = ["@Vojcik"]
    RAISE_ON_EMPTY = True

    REGIONS = tuple(region(f"Gmina {name}", municipality=name) for name in _GMINAS)

    WASTE_TYPES: ClassVar[list] = [
        wt.GENERAL_WASTE,
        wt.METAL,
        wt.PLASTIC,
        wt.PAPER,
        wt.GLASS,
        wt.ORGANIC,
        wt.OTHER,
        wt.BULKY_WASTE,
        wt.ELECTRONICS,
        wt.TEXTILES,
    ]

    TEST_CASES: ClassVar[dict] = {
        "Branszczyk / Rejon 5": {"municipality": "Brańszczyk", "district": "Rejon 5"},
        "Branszczyk / Rejon 1": {"municipality": "Brańszczyk", "district": "Rejon 1"},
        "Rozan / Rejon I": {"municipality": "Różan", "district": "Rejon I"},
        "Rozan / Firmy": {"municipality": "Różan", "district": "Firmy"},
        "Rzasnik / Rejon II": {"municipality": "Rząśnik", "district": "Rejon II"},
        "Siennica / Rejon S-I": {"municipality": "Siennica", "district": "Rejon S-I"},
    }

    PARAMS = (
        cascading_select(
            ("municipality", field_terms.MUNICIPALITY),
            ("district", field_terms.DISTRICT),
        ),
    )

    HOWTO: ClassVar[dict] = {
        "en": (
            "Pick your gmina, then your rejon. Each rejon lists the towns (or, "
            "for a town split between rejony, the streets) it covers; some gminas "
            "also publish separate schedules for businesses, schools or "
            "multi-family housing. The sheets are at https://rdf.pl/harmonogramy/."
        ),
    }

    retrieve = LookupChainRetriever(
        steps=(Lookup(_MEDIA_API, params=_search, pick=_pdf_url),),
        url=lambda pdf_url, **_: pdf_url,
    )

    parse = PdfWordLayoutParser(min_words=100)

    preprocess = Compose(_grid, _rows)

    transform = ICSTransformer(
        type_value_map={
            MIXED: wt.GENERAL_WASTE,
            METAL_PLASTIC: [wt.METAL, wt.PLASTIC],
            PLASTIC_METAL: [wt.PLASTIC, wt.METAL],
            PAPER: wt.PAPER,
            GLASS: wt.GLASS,
            BIO: wt.ORGANIC,
            # The canonical vocabulary has no type for ash or for tyres;
            # carry_raw_label keeps the two apart under OTHER.
            ASH: wt.OTHER,
            TYRES: wt.OTHER,
            BULKY: wt.BULKY_WASTE,
            ELECTRONICS: wt.ELECTRONICS,
            BULKY_ELECTRONICS: [wt.BULKY_WASTE, wt.ELECTRONICS],
            ELECTRONICS_BULKY: [wt.ELECTRONICS, wt.BULKY_WASTE],
            TEXTILES: wt.TEXTILES,
        },
        carry_raw_label=True,
    )

    @classmethod
    def get_choices(cls, field: str, selections: dict) -> list:
        """Options for one cascade level: the gminas, then the gmina's rejony."""
        if field == "municipality":
            return sorted(_GMINAS)
        if field == "district":
            try:
                gmina = _gmina(**selections)
            except SourceArgumentNotFoundWithSuggestions:
                # A gmina the form does not offer has no rejony to list.
                return []
            return [
                (f"{name}: {district.covers}", name)
                for name, district in gmina.districts.items()
            ]
        return []
