EDCS Corpus Compiler

Builds reproducible corpora of Latin inscriptions from Epigraphik-Datenbank Clauss/Slaby (EDCS) exports, for use in corpus software such as AntConc. Each corpus has a key from which anyone with the same source files can rebuild it exactly. Standard-library Python 3.8+; the window needs Tkinter.

Data and credit

Inscription data: Epigraphik-Datenbank Clauss/Slaby (EDCS), founded by Manfred Clauss and Wolfgang A. Slaby, University of Zurich, https://edcs.hist.uzh.ch/. The exports in data/ are reproduced with the permission of the EDCS project for scientific purposes only and are not covered by the MIT licence. No EDCS images are included. Cite EDCS if you use the data.

Do not edit or rename the files in data/: their exact contents and names determine which inscriptions a key selects.

Running it
Install Python 3.8 or later.
Download this repository (Code → Download ZIP) and unzip it. Keep EDCS_Corpus_Compiler.py and the data folder side by side in the same folder.
Open the script: double-click it, or open a terminal in that folder and type python EDCS_Corpus_Compiler.py (python3 on macOS).
To build a new corpus, tick the sites, set the number of inscriptions and any filters, choose where to save, and click Build Corpus.
To rebuild a corpus from the article, paste its key into the Key field (this sets and locks every setting), choose where to save, and click Build Corpus. Clear Key unlocks the settings.

Sites are recognised by filename (thugga.txt → T). Codes: A Ammaedara, BR Bulla Regio, C Carthage, H Hadrumetum, L Lambaesis, MA Mactaris, MU Mustis, R Rome, S Sufetula, T Thugga, TB Thibursicum Bure, UM Uchi Maius. Combine with + (L+T), or use ALL.

The key
T-A4GX-TH3Z-B7XC-MSKN-OAUA-2000-ND-GE-F1-L0-38
Part	Meaning
T	site code(s)
A4GX-…-OAUA	seed (96 random bits)
2000	number of inscriptions
ND / D<start>-<end>	no date filter / date range (N = BCE)
GI / GE / GO	Greek included / excluded / only
F0 / F1	fragments kept / excluded
L<min>-<max>	length filter in characters (absent if unused)

Each eligible inscription is scored as SHA-256(seed | dataset_fingerprint | EDCS-ID) and the lowest n are taken, which is equivalent to simple random sampling. The fingerprint hashes the source files, so changed data gives a different corpus.

Text processing

Metadata lines are removed, except the EDCS-ID and dating line; editorial expansions in (…) and <…> are discarded; restored letters in […] are kept; U becomes V; and thirty common abbreviations are joined into single tokens (D M S → DMS). These are analytical choices: the output is not a transcription of the stone.

Output

.txt (for AntConc), .csv or .json, chosen by file extension. Each build also writes <output>.manifest.json, recording the key, settings and file hashes so a rebuild can be checked.

Development and AI disclosure

The Compiler was built by a humanities researcher who needed to compile corpora of several thousand inscriptions for corpus-linguistic analysis, which could not practically be done by hand. The design, method, text-processing rules and requirements are the author's own, developed iteratively through repeated testing and revision; the code was written with the assistance of generative AI (Claude, Anthropic). The author tested the tool and checked its output against the source data.

Licence

Code: MIT License. EDCS data: see above.
