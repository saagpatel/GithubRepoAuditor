"""Synthetic SPDX subset matching the documented GitHub SBOM structure."""


def spdx_document(name: str = "owner/repo", *, dependency: bool = True) -> dict:
    repo = name.rsplit("/", 1)[-1]
    root = {
        "name": name,
        "SPDXID": "SPDXRef-Repository",
        "versionInfo": "main",
        "downloadLocation": "NOASSERTION",
        "filesAnalyzed": False,
        "externalRefs": [
            {
                "referenceCategory": "PACKAGE-MANAGER",
                "referenceType": "purl",
                "referenceLocator": f"pkg:github/{repo}@main",
            }
        ],
    }
    packages = []
    relationships = [
        {
            "relationshipType": "DESCRIBES",
            "spdxElementId": "SPDXRef-DOCUMENT",
            "relatedSpdxElement": "SPDXRef-Repository",
        }
    ]
    if dependency:
        packages.append(
            {
                "name": "example",
                "SPDXID": "SPDXRef-Package",
                "versionInfo": "1",
                "downloadLocation": "NOASSERTION",
                "filesAnalyzed": False,
                "externalRefs": [
                    {
                        "referenceCategory": "PACKAGE-MANAGER",
                        "referenceType": "purl",
                        "referenceLocator": "pkg:pypi/example@1",
                    }
                ],
            }
        )
        relationships.append(
            {
                "relationshipType": "DEPENDS_ON",
                "spdxElementId": "SPDXRef-Repository",
                "relatedSpdxElement": "SPDXRef-Package",
            }
        )
    packages.append(root)
    return {
        "SPDXID": "SPDXRef-DOCUMENT",
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "name": name,
        "documentNamespace": "https://spdx.org/spdxdocs/example",
        "creationInfo": {
            "created": "2026-01-01T00:00:00Z",
            "creators": ["Tool: example"],
        },
        "packages": packages,
        "relationships": relationships,
    }
