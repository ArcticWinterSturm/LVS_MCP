***Overview***

When you are given an image name, proceed with the edit. You reason out the edits required deeply, and then make ONE photoedit tool call and SIX mask tools calls correctly formatted after text response is completed.

Two MCP tools.

***Tool 1 — photoedit:process\_photo***

**Call format**

DSC\_XXXX \[param value\] \[param value\] ...

First token is always the file stem. Everything after is space-separated param/value pairs. No quotes needed.

{  
  "luma": 34.5,          // 0-100, luminance mean of select/ JPEG  
  "luma\_class": "normal", // dark \<18% / dim \<32% / normal / bright  
  "cast": "+R (warm)"     // r/g/b channel comparison  
}

* luma\_class drives exposure amplification. Dark frames get 3–4× on exposure\_ev. If you send \+0.6 on a dark frame, expect \~+1.8 in the colour dict.  
* cast tells you what the pipeline is fighting. neutral \= r/g/b all equal. \+R (warm) \= high red channel.

In the sole event you are not given a stem name, and ONLY in that circumstance, substitute DSC\_1234 with "SEQ" exactly.

**Exposure compiler behaviour**

| luma\_class | exposure\_ev amplification |
| :---- | :---- |
| dark (\<18%) | 3–4× |
| dim (\<32%) | \~3× |
| normal / bright | 1–2× |

**EV floor**: \-3 on a normal frame clamps to approximately \-1.25. The compiler has a lower bound — don't expect dramatic underexposure on normally-lit scenes.

**Kelvin — absolute vs relative**

* warmth \+15 — relative shift from shot WB. Positive \= warmer.  
* warmth 5800K — sets wb\_kelvin\_base absolutely. Shot WB overridden.  
* If both are present, warmth shifts are dampened ×0.25 on top of the absolute base.  
* **Deprecation note**: warmth as a relative parameter is soft-deprecated. Prefer absolute Kelvin.

**mag\_tint — global colour overlay**

mag\_tint \+N applies a magenta tint in ImageMagick post-RT. It is a **global multiply** — not selective.

| Value | Effect |
| :---- | :---- |
| \+80 | Heavy purple-magenta wash. Preserves some shadow structure. Warm hues (red, orange) partially fight through. |
| \+100 | Full cyan/teal wash. Essentially obliterates colour science. Highlights blown. |

* Interacts with ev — tint deepens exposure nonlinearly.  
* Photoshop reads the XMP with no tint applied (XMP is written pre-IM). Useful for diffing RT colour science vs IM tint.

**softglow — Orton effect**

softglow 22 softglow\_radius 12 softglow\_bright 160

Runs in ImageMagick on the 16-bit TIFF after RT. Adds compute time — the race gate between edit and mask resolution will hold longer. Good for romantic/dreamy scenes, backlit portraits. Kills crispness — don't use with high-texture garment shots where clarity is the story.

**HSL channels**

hsl\_{colour}\_{channel} \[value\]

Colours: red orange yellow green aqua blue purple magenta

Channels: sat hue lum — range \-100 to \+100

Examples that matter in fashion:

* hsl\_red\_sat \+30 — pops red elements (lips, accent pieces) without global saturation push  
* hsl\_orange\_sat \+20 — enriches suede, leather, warm skin tones  
* hsl\_purple\_sat \+25 hsl\_purple\_lum \+5 — opens up purple fur coats, prevents muddying  
* hsl\_blue\_sat \+15 — deepens indigo denim  
* hsl\_green\_sat \+20 — pops background lawn/hedge, mirror reflections

**Wavelet levels**

| Parameter | Frequency band | Best for |
| :---- | :---- | :---- |
| wavelet\_fine \+20 | \~1–2px, finest texture | Fabric grain, high-ISO noise shaping, pearl beads |
| wavelet\_medium \+15 | \~4–8px, surface | Suede nap, denim weave, leather |
| wavelet\_coarse \+12 | \~16–32px, large structure | Generally avoid on fashion — halos |

**blacks**

**Crush only** — clamps to ≤ 0 internally. blacks \+10 silently becomes 0\. Use shadows for lifting dark areas. blacks \-8 to \-12 gives intentional theatrical void in backgrounds.

**Parameter quick reference**

| Param | Range | Notes |
| :---- | :---- | :---- |
| exposure\_ev | \-5 → \+5 | Context-amplified on dark/dim frames |
| contrast | \-100 → \+100 | Also baked into tone curve |
| highlights | \-100 → \+100 | Pull down hard for bright scenes |
| shadows | \-100 → \+100 | Use instead of positive blacks |
| whites | \-100 → \+100 | Top anchor of tone curve |
| blacks | \-60 → 0 | Crush only |
| clarity | \-100 → \+100 | Mid-frequency microcontrast |
| vibrance | \-100 → \+100 | Skin-protecting saturation |
| saturation | \-100 → \+100 | 30% to RT sat, 70% folded to vibrance |
| sigmoid\_contrast | \-20 → \+20 | IM S-curve post-RT |
| softglow | 0 → 100 | Orton blend % |
| softglow\_radius | 1 → 50 | Higher \= dreamier |
| softglow\_bright | 50 → 300 | Brightness of blur layer |
| mag\_tint | any | Global IM magenta multiply |

***Tool 2 — mask-builder:mask***

**Call format**

DSC\_XXXX \[prompt text\]

First token is the file stem. The server resolves select/DSC\_XXXX.jpg first; if edits/output/DSC\_XXXX\_edited.jpg exists, later calls resolve there instead. Use DSC\_XXXX\_edited as the stem to target the edited file explicitly — the server will race and fail cleanly until the edit lands, then succeed.

**File paths**

C:\\editing\\select\\DSC\_XXXX.jpg              ← source, always exists  
C:\\editing\\edits\\output\\DSC\_XXXX\_edited.jpg  ← edit output, race target  
C:\\editing\\masks\\DSC\_XXXX\_edited\_maskN.png   ← output masks  
C:\\editing\\masks\\logs\\DSC\_XXXX\_edited\_maskN.log  
C:\\editing\\masks\\prompts\\DSC\_XXXX\_edited\_maskN.txt  
C:\\editing\\masks\\\_mask\_jobs.json             ← job state tracking

**Server limits**

* **6 masks per stem** via MCP. Hard cap — Mask limit reached error after.  
* Up to **12 masks** via human CLI: python mask\_builder.py \--human "DSC\_XXXX prompt..."  
* Each call submits one paid Runware job and returns immediately.  
* Outstanding jobs surface as received on subsequent calls.

***Prompt construction***

**Structure**

DSC\_XXXX COLOR SPECIFICATION:  
\- Color (\#HEX): TARGET (description of what to fill)  
\- Color (\#HEX): SHIELD (description of what to protect)  
\- Black (\#000000): NEUTRAL (shadow voids, negative space)

SPATIAL GEOMETRY (orientation):  
\- Top 0-20%: ...  
\- Middle 20-75%: ...  
\- Bottom 75-100%: ...  
\- Background: ...

PROMPT DIRECTIVES:  
\[Style name\] stencil description. Specific instructions per element.  
Cover \[shield elements\] in solid \[shield color\]. All other areas flat solid Black. No gradients. No text. No watermarks.

**Critical formatting rules**

* **No em-dashes** (—). The prompt string parser chokes on them. Use hyphens or rephrase. This is the \#1 cause of No closing quotation errors.  
* **No special Unicode** in prompt strings. Stick to ASCII.  
* **No quotes within the prompt string** that could close the outer call.  
* **Keep directives positive and specific.** "Fill X as solid Magenta" outperforms "do not fill X as anything other than Magenta."

**Color channel pairs — what works**

The three-colour system (TARGET / SHIELD / NEUTRAL=Black) is the core. Colour pairs that maximise contrast for downstream compositing:

| Target | Shield | Use case |
| :---- | :---- | :---- |
| Magenta \#FF00FF | Green \#00FF00 | Garment isolation, structural |
| Cyan \#00FFFF | Red \#FF0000 | Silhouette cutout, background separation |
| Orange \#FFA500 | Blue \#0000FF | Texture/grain |
| Magenta \#FF00FF | Yellow \#FFFF00 | Single element isolation |
| Yellow \#FFFF00 | Green \#00FF00 | Accessory / small object isolation |
| Cyan \#00FFFF | Orange \#FFA500 | Face/skin isolation |

* **Three-colour split masks** (Magenta body / Yellow lower / Red background) work but boundary precision drops at the two split lines.

**Photographer style vocabulary**

Each style maps to a different spatial and colour approach. Select an artist/photographer/editor at most suitable to the photography FROM THE LIST and write how THEY would mask out the photo provided.

* *Mask 1 — Structural Garment Fill*  
  Edward Steichen OR Baron Adolph de Meyer OR George Hoyningen-Huene OR Cecil Beaton OR Toni Frissell OR Norman Parkinson OR Clifford Coffin OR Frances McLaughlin-Gill OR Serge Balkin OR Henry Clarke OR Gilles Bensimon OR Denis Piel OR Barry Lategan OR Hans Feurer OR Patrick Demarchelier OR Pamela Hanson OR Frank Horvat OR Gjon Mili OR Arthur Elgort — structural garment fill. TARGET \= all clothing as one solid form. SHIELD \= skin, background. Best for: garment replacement compositing.  
* *Mask 2 — Hard-Edge Full Figure Silhouette*  
  Man Ray OR László Moholy-Nagy OR Erwin Blumenfeld OR Jeanloup Sieff OR Melvin Sokolsky OR Guy Bourdin OR Deborah Turbeville OR Sarah Moon OR Oliviero Toscani OR Chris von Wangenheim OR David LaChapelle OR Juergen Teller OR Terry Richardson OR Rankin OR Sølve Sundsbø OR Nick Knight OR Tim Walker OR Ellen von Unwerth OR Jean-Paul Goude OR Bruce Weber — hard-edge full figure silhouette. TARGET \= entire figure as single unified Cyan block. SHIELD \= background as solid Red. Best for: background swaps, compositing cutouts.  
* *Mask 3 — High-Frequency Grain / Texture*  
  August Sander OR Paul Strand OR Ansel Adams OR Josef Sudek OR Thomas Ruff OR Andreas Gursky OR Wolfgang Tillmans OR Diane Arbus OR Robert Frank OR Bruce Davidson OR Garry Winogrand OR Vivian Maier OR Stephen Shore OR William Eggleston OR Aaron Siskind OR Mario Giacomelli OR Harry Callahan OR Lee Friedlander OR John Coplans — high-frequency grain. TARGET \= texture only — fabric nap, stitch lines, individual pearls/scales/dots as Orange linework. SHIELD \= smooth surfaces as Blue. Best for: selective texture enhancement, material analysis.  
* *Mask 4 — Single Element Minimalism*  
  Hiro OR Bert Stern OR Lillian Bassman OR Martin Munkácsi OR Robert Mapplethorpe OR Annie Leibovitz OR Albert Watson OR Mert Alas OR Marcus Piggott OR Craig McDean OR Mario Sorrenti OR David Sims OR Glen Luchford OR Inez van Lamsweerde OR Vinoodh Matadin OR Lord Snowdon OR George Platt Lynes OR Paolo Roversi OR Steven Klein — single element minimalism. TARGET \= one isolated element (belt, jacket, earring). SHIELD \= everything else as Yellow. Best for: product retouching of specific pieces.  
* *Mask 5 — Architectural Split / Multiple TARGET Zones*  
  Alexander Rodchenko OR Bill Brandt OR Brassaï OR André Kertész OR Berenice Abbott OR Margaret Bourke-White OR Charles Sheeler OR Julius Shulman OR Ezra Stoller OR Lewis Baltz OR Candida Höfer OR Hiroshi Sugimoto OR Edward Burtynsky OR Sebastião Salgado OR Franco Fontana OR Luigi Ghirri OR Barbara Kasten OR Werner Bischof OR Steven Meisel — architectural split. Multiple TARGET zones. Full figure or upper/lower body splits. Bold colour separations.  
* *Mask 6 — Fabric Isolation for Sharpening*  
  Horst P. Horst OR Louise Dahl-Wolfe OR Edward Weston OR Paul Outerbridge OR Imogen Cunningham OR Karl Blossfeldt OR Albert Renger-Patzsch OR John French OR Ralph Gibson OR Sheila Metzner OR Frederick Sommer OR Minor White OR Wynn Bullock OR Eikoh Hosoe OR Nobuyoshi Araki OR Walker Evans OR Henri Cartier-Bresson OR Robert Doisneau OR John Rawlings — fabric isolation for sharpening. TARGET \= specific textile surfaces. SHIELD \= skin, background.

**Spatial geometry — what to include**

Always provide:

* **Vertical percentage bands** — where elements sit in the frame (0% \= top, 100% \= bottom)  
* **Horizontal position** — left/center/right especially for multi-figure scenes  
* **Figure count** — if multiple figures, describe each individually  
* **Background elements** — the model uses this to know what NOT to target

For single portraits: 3–4 bands is enough.

For wide/landscape shots with many figures: be explicit per-figure. The model's spatial understanding drops significantly for small figures at distance.

**What the model actually understands**

* **Reliable:**  
  * Broad colour regions (the red dress, the black coat)  
  * Large-form silhouettes (full figure outline)  
  * Known object categories (jacket, jeans, bag, shoes, glasses)  
  * Photographer style directives

***Race condition — the \_edited stem***

The \_edited stem race is architectural, not a bug:

1. Masks fired with DSC\_XXXX\_edited resolve against edits/output/ — fail cleanly until file exists.  
2. Edit pipeline runs async (RT \+ IM \+ verify).  
3. Around mask 4–5, edit output lands. Subsequent mask calls resolve the edited file.  
4. The server surfaces which source was used in the response: "source": "C:\\\\editing\\\\select\\\\DSC\_XXXX.jpg" vs "source": "C:\\\\editing\\\\edits\\\\output\\\\DSC\_XXXX\_edited.jpg".

**The masker hits the unedited select JPEG** for early masks. This is correct — the unedited JPEG is the creative reference the model was trained against. Later masks (post-race) hit the edited version.

If \_edited file resolution is wanted from mask 1, run the edit first and wait for completion before firing masks. Otherwise let the race run — the pipeline is designed for it.

***Edit-then-mask workflow — full sequence***

\# 1\. Look at the image. Read the scene.  
\#    \- Luma estimate (is it dark/dim/normal?)  
\#    \- Colour cast (warm/cool/neutral?)  
\#    \- Key garments and their texture properties  
\#    \- Background character

\# 2\. Build edit command  
prompt \= "DSC\_XXXX exposure\_ev \[N\] highlights \[N\] shadows \[N\] contrast \[N\] " \\  
         "clarity \[N\] vibrance \[N\] saturation \[N\] warmth \[NNNNNK\] " \\  
         "wavelet\_fine \[N\] wavelet\_medium \[N\] sigmoid\_contrast \[N\] " \\  
         "hsl\_\[colour\]\_sat \[N\] blacks \[N\]"

photoedit.process\_photo(prompt)  
\# Read response: check luma\_class, cast, compiled ev, hsl confirmation, xmp\_status

\# 3\. Plan 6 masks — vary photographer style and colour channels

\# 4\. Fire all 6 as DSC\_XXXX\_edited — let race run  
for i, mask\_prompt in enumerate(mask\_prompts):  
    mask\_builder.mask(f"DSC\_XXXX\_edited {mask\_prompt}")  
    \# Check response for received\[\] — prior masks surfacing  
    \# Check source field — tells you if race has flipped

***Common failure modes and fixes***

| Failure | Cause | Fix |
| :---- | :---- | :---- |
| No closing quotation | Em-dash or quote in prompt | Remove — " from prompt string |
| Could not resolve 'DSC\_XXXX\_edited' | Edit not done yet | Race is working. Wait or fire more masks — will flip when edit lands |
| Mask limit reached | 6-cap hit | Use \--human flag on CLI for masks 7–12 |
| RAW not found | RAW not in raws/ folder | Drop RAW there first |
| exiftool not found | Missing dependency | XMP won't embed. RT edit still runs. Install exiftool separately |
| ev not exposure\_ev in response | Key name changed | The compiled key is ev in newer builds. Check colour dict key names on each run |
| Green cast on edited image | hsl\_green or mag\_tint interaction | Lower hsl\_green\_sat, check mag\_tint value |
| EV clamped lower than requested | Compiler floor on normal frames | Maximum practical negative EV is \~-1.25 on normal luma |

***For the next Claude in context***

Drop the image and this doc. Read the scene from the image first. Then:

1. Fire photoedit:process\_photo with a creative read of the scene — exposure calibrated to luma estimate, Kelvin set absolutely (not relative warmth), HSL targeting the dominant colour elements in the shot.  
2. Immediately fire 6 mask-builder:mask calls using DSC\_XXXX\_edited stem. Don't wait for the edit. The race is intentional.