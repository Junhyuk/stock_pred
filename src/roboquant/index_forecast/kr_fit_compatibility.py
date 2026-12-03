"""Audited Korean price-only captures; hashes of the captured and consuming releases."""

# Captured on bf81f69066030b4be5c03be35221a1ab63906d2e. The consuming hash
# covers the complete fit_protocol runtime source list, including its verifier.
CAPTURE_SOURCE = 'f207888f24b5e50fb506b46443beb23500159b513cd1cb6af0a5f23e9f22b931'
CONSUMER_SOURCE = '856f5c3a590b10b8262077815c8ba0d998fa88ba335bf80580358917bb0d3bcc'
ARTIFACTS = {
    'KOSPI': '7c500ba4f2275a2ac418c40591c3818717bb7c8de8f9808c99b7270a4bc04919',
    'KOSDAQ': 'f115fcbce8e3c5b22f6df0a283f90d83c8269bdc11aba704351570a5563a4c03',
}


def attested_capture(market, artifact, current):
    captured = artifact['snapshot']['runtime']
    return (market in ARTIFACTS and artifact['artifact_hash'] == ARTIFACTS[market]
            and captured['source_hash'] == CAPTURE_SOURCE
            and current['source_hash'] == CONSUMER_SOURCE
            and captured['packages'] == current['packages'])
