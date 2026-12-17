
def normalize_scheme_name(scheme_name):
    if scheme_name is None:
        return None

    cleaned_name = scheme_name.strip().lower()

    return cleaned_name


def normalize_cas_data(cas_data):
    normalized_data = cas_data.copy()

    normalized_schemes = []

    for scheme in cas_data["schemes"]:
        normalized_name = normalize_scheme_name(
            scheme.get("scheme_name")
        )

        normalized_scheme = scheme.copy()
        normalized_scheme["normalized_scheme_name"] = normalized_name

        normalized_schemes.append(normalized_scheme)

    normalized_data["schemes"] = normalized_schemes

    return normalized_data
