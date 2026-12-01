import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from scrapper import Scrapper
from utils import (
    TIMEOUT_MAX, bool_or_none, clean_city, clean_float, clean_int, clean_str,
    extract_balcony_info, extract_elevator_info, extract_energy_class_info,
    extract_furnished_info, extract_heating_type, extract_parking_info,
    extract_property_type_info, extract_rental_amounts, filter_keywords,
)


class ScrapperBienveo(Scrapper):
    """Collecte les logements en location a 30 km autour du code postal."""

    uses_link_pagination = True

    def __init__(self, annonce_type: str):
        if annonce_type != "location":
            raise ValueError("Bienveo est configure uniquement pour la location.")
        super().__init__(
            "bienveo", "https://www.bienveo.fr/",
            "rechercher?{search_parameters}&page={page_num}",
            {"annonce_type": {"location": ["RENT"]}}, annonce_type,
        )

    def get_parameters(self, p, code_postal: str, text: str) -> dict:
        if not re.fullmatch(r"\d{5}", code_postal):
            raise ValueError(f"Code postal Bienveo invalide : {code_postal!r}")
        if text:
            raise ValueError("La recherche textuelle Bienveo n'est pas prise en charge.")
        response = p.request.post(
            "https://bo.bienveo.fr/api/search/offer_zones",
            data={"query": code_postal, "page": 1}, timeout=TIMEOUT_MAX,
        )
        if not response.ok:
            raise RuntimeError(f"[{self.type}] Recherche du code postal impossible : HTTP {response.status}")
        zones = response.json()
        if not isinstance(zones, list):
            raise ValueError("Format des communes Bienveo invalide.")
        zone = next(
            (zone for zone in zones if isinstance(zone, dict)
             and zone.get("type") == "city" and zone.get("postalCode") == code_postal
             and zone.get("name")),
            None,
        )
        if zone is None:
            raise ValueError(f"Code postal Bienveo introuvable : {code_postal}")
        # Le rayon Bienveo est centre sur le code postal. Plusieurs communes
        # du meme code postal dans place font retourner zero resultat au site.
        return {"search_parameters": urlencode({
            "tab": "RENT", "type": ["Appartement", "Maison"],
            "place": f"{zone['name']}:{code_postal}", "distance": "30km",
        }, doseq=True)}

    def _results(self, page) -> tuple[list, int]:
        soup = BeautifulSoup(page.content(), "html.parser")
        script = soup.select_one("#__NEXT_DATA__")
        if script is None:
            raise ValueError(f"Resultats Bienveo introuvables : {page.url}")
        data = json.loads(script.get_text())
        response = data.get("props", {}).get("pageProps", {}).get("defaultSearchResponse")
        if not isinstance(response, dict):
            raise ValueError(f"Structure des resultats Bienveo inconnue : {page.url}")
        if response.get("timed_out") or response.get("_shards", {}).get("failed", 0):
            raise RuntimeError(f"[{self.type}] Resultats incomplets : {page.url}")
        hits = response.get("hits", {})
        if not isinstance(hits, dict):
            raise ValueError(f"Structure des resultats Bienveo inconnue : {page.url}")
        total = hits.get("total", {})
        if not isinstance(total, dict):
            raise ValueError(f"Total des resultats Bienveo invalide : {page.url}")
        offers = hits.get("hits")
        count = total.get("value")
        if (not isinstance(offers, list) or type(count) is not int or count < 0
                or total.get("relation") != "eq"):
            raise ValueError(f"Pagination Bienveo invalide : {page.url}")
        return offers, count

    def get_next_page_url(self) -> str | None:
        offers, total = self._results(self.page)
        parts = urlsplit(self.page.url)
        parameters = dict(parse_qsl(parts.query))
        page = int(parameters.get("page", "1"))
        if page < 1:
            raise ValueError(f"Numero de page Bienveo invalide : {self.page.url}")
        if not offers:
            if total:
                raise ValueError(f"Page Bienveo vide malgre {total} resultats : {self.page.url}")
            return None
        # Les pages sont de 15 annonces ; la derniere peut etre incomplete.
        if (page - 1) * 15 + len(offers) >= total:
            return None
        parameters = [(key, value) for key, value in parse_qsl(parts.query) if key != "page"]
        parameters.append(("page", str(page + 1)))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(parameters), ""))

    def _extract_annonce(self, offer: dict) -> dict | None:
        property_type = extract_property_type_info(offer.get("type"))
        if property_type not in {"Appartement", "Maison"}:
            return None
        transaction = offer.get("transaction") or {}
        if transaction.get("code") != "L":
            return None
        title = clean_str(offer.get("title"))
        reference = clean_str(offer.get("reference"))
        if not title or not reference:
            raise ValueError("Annonce Bienveo sans titre ou reference.")
        description = clean_str(BeautifulSoup(
            offer.get("description") or "", "html.parser",
        ).get_text(" ", strip=True)) or None
        if not filter_keywords(title, description):
            return None
        data = offer.get("data")
        if not isinstance(data, dict):
            raise ValueError(f"Caracteristiques Bienveo introuvables : {reference}")

        def value(key):
            field = data.get(key) or {}
            return field.get("value") if field.get("public") is not False else None

        city, postcode = clean_str(value("ville")), clean_str(value("code_postal"))
        if not city or not re.fullmatch(r"\d{5}", postcode or ""):
            raise ValueError(f"Ville ou code postal Bienveo absent : {reference}")
        values = [title, description]
        energy = clean_str(value("chauffage_energie"))
        energy = {"fuel": "fioul", "électricité": "électrique"}.get(energy, energy)
        heating = extract_heating_type(" ".join(
            str(item) for item in [energy, value("chauffage_type")] if item
        ))
        furnished = bool_or_none(value("meuble"))
        private_price = transaction.get("privatePrice") is True
        rent = None if private_price else clean_float(value("loyer_mensuel"))
        charges = None if private_price else clean_float(value("charges_locatives"))
        total = None if private_price else clean_float(value("loyer_mensuel_cc"))
        # Certains flux renseignent le loyer CC dans le champ loyer_mensuel.
        if bool_or_none(value("loyer_est_cc")) is True:
            if total is None:
                total = rent
            rent = None
        if not private_price and total is None and rent is None:
            price = clean_float(transaction.get("price"))
            if bool_or_none(value("loyer_est_cc")) is True:
                total = price
            else:
                rent = price

        def amenity(keys, extractor):
            flags = [bool_or_none(value(key)) for key in keys]
            if True in flags:
                return True
            if any(flag is not None for flag in flags):
                return False
            return extractor(values)

        characteristics = [
            f"{field['description']} : {field['value']}"
            for key, field in data.items()
            if key in {
                "surface_habitable", "nb_pieces_logement", "etage", "nombre_etages",
                "chauffage_energie", "chauffage_type", "dpe_etiquette_conso",
                "balcon", "terrasse", "ascenseur", "meuble", "annee_construction",
            } and field.get("public") is not False and field.get("value") is not None
            and field.get("description")
        ]
        return {
            "site": self.type, "titre": title, "ville": clean_city(f"{city} {postcode}"),
            "type": property_type,
            "meuble": extract_furnished_info(
                ["oui" if furnished else "non"] if furnished is not None else values
            ),
            "surface": clean_float(value("surface_habitable")),
            "pieces": clean_int(value("nb_pieces_logement")),
            **extract_rental_amounts([rent], [charges], [total]),
            "depot": None if private_price else clean_float(value("depot_garantie")),
            "frais_agence": None if private_price else clean_float(value("honoraires_location")),
            "étage": clean_int(value("etage")),
            "ascenseur": amenity(["ascenseur"], extract_elevator_info),
            "chambres": clean_int(value("nombre_de_chambres")),
            "salles_de_bain": clean_int(value("nb_salles_de_bain")),
            "balcon": amenity(["balcon", "terrasse"], extract_balcony_info),
            "chauffage_type": heating["type"], "chauffage_mode": heating["mode"],
            "parking": amenity(
                ["avec_stationnement", "possede_parking", "garage", "nb_parkings"],
                extract_parking_info,
            ),
            "classe": extract_energy_class_info([value("dpe_etiquette_conso")]),
            "étages_total": clean_int(value("nombre_etages")),
            "année": clean_int(value("annee_construction")),
            "caracteristiques": characteristics, "description": description,
            "annonceur": clean_str((offer.get("advertiser") or {}).get("nom")),
            "type_annonceur": "Professionnel",
            "url": self.base_url + "offre/" + quote(reference, safe=""),
            "date_annonce": offer.get("inputAt") or offer.get("createdAt"),
            "date_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def scrap(self, el):
        offers, _ = self._results(el)
        annonces, seen = [], set()
        for hit in offers:
            if not isinstance(hit, dict) or not isinstance(hit.get("_source"), dict):
                raise ValueError(f"Annonce Bienveo invalide : {el.url}")
            annonce = self._extract_annonce(hit["_source"])
            if annonce is not None and annonce["url"] not in seen:
                annonces.append(annonce)
                seen.add(annonce["url"])
        return annonces
