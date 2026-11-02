# Knight Intake architecture

Knight Intake turns one broker email into an evidence-backed first review for a commercial auto underwriter. It recommends **route, refer or decline** under Knight's supplied mock guideline. It never approves, prices, quotes or binds.

Two principles shape the design:

1. **Evidence before recommendations.** Every fact traces to a source location, method and confidence. A deterministic, versioned rules engine alone produces the recommendation. The AI is advisory and never feeds the rules.
2. **Protection by default.** Source documents and personal data are encrypted at rest, hidden in the default review, released only to an authorized reviewer with a reason, and audited. The external model sees only an allowlisted, pseudonymized view.

This page separates what is **implemented and running locally** from what is **proposed for production**. Verified controls and test evidence are in [LOCAL_SECURITY.md](LOCAL_SECURITY.md).

## Implemented: local prototype

```mermaid
flowchart LR
  subgraph U["Untrusted input"]
    EM["Simulated broker email<br/>attachments: PDF, XLSX, images, ZIP"]
  end

  subgraph L["Local machine · trusted OS account · Streamlit on 127.0.0.1 only"]
    subgraph EV["Evidence pipeline"]
      UN["Safe unpack<br/>size · depth · ratio limits<br/>never written by filename"] --> DD["SHA-256 content dedupe"]
      DD --> BL[("Encrypted originals")]
      BL --> TMP["Private temp copy<br/>removed after parsing"]
      TMP --> PR["Local parsing<br/>Excel cells · PDF text<br/>macOS Vision OCR"]
      PR --> OCR[("Encrypted OCR cache")]
      PR --> OB["Observations<br/>location · method · confidence"]
      OB --> RC["Reconciliation<br/>conflicts kept explicit"]
      RC --> TF["Typed facts"]
      TF --> RU["Deterministic rules<br/>guideline v2 · R01–R16"]
      RU --> REC["Recommendation<br/>route · refer · decline"]
    end

    subgraph AIB["Advisory AI branch"]
      AL["Allowlist + aliases<br/>pseudonymized-v1"]
      MAP[("Local citation map<br/>E-id → original evidence<br/>encrypted, never sent")]
      VAL["Schema validation<br/>citation-ID check"]
      ADV["Advisory analysis<br/>sources restored locally"]
      AIC[("Encrypted AI cache")]
    end

    subgraph APP["Review application"]
      SI["Sign-in<br/>PBKDF2 · lockout · expiry"] --> RB["Server-side role checks<br/>viewer · reviewer · admin"]
      RB --> RV["Redacted default review"]
      RV --> GR["Reasoned, 5-minute<br/>source grant"]
      GR --> CO["Structured correction<br/>reviewer = signed-in account"]
      CO --> NR["New run<br/>earlier runs preserved"]
    end

    DB[("SQLite<br/>sensitive fields encrypted")]
    AU[("HMAC-linked audit chain")]
    PV[["Private folder outside data<br/>key · password hashes · audit anchor"]]
  end

  subgraph X["External provider"]
    FW["Fireworks · GPT-OSS-120B<br/>official OpenAI SDK"]
  end

  EM --> UN
  TF --> AL
  AL --> MAP
  AL -- "HTTPS to the official host only" --> FW
  FW --> VAL --> ADV
  VAL --> AIC
  ADV --> RV
  ADV --x|"never an input"| RU
  REC --> RV
  NR --> RC
  APP -.-> AU
  AU -.-> PV

  classDef ext fill:#fff4e5,stroke:#b7791f
  classDef store fill:#eef6f4,stroke:#2f855a
  class FW ext
  class BL,OCR,DB,AU,AIC,MAP store
```

Everything inside the local boundary runs on one laptop today. The hosted model is the only external component.

## Components and design decisions

| Area (brief) | Implemented | Why |
|---|---|---|
| **Email ingestion** | Simulated email (sample pack or upload form). Archives unpacked in memory with member, size, compression-ratio and depth limits; symlinks skipped, unsafe paths flagged; members never written by name. Each original stored once under its SHA-256. | Real packages contain nested archives and duplicates. Hash-based storage stops copies becoming extra drivers or vehicles. |
| **Document processing** | Classification from headings, table headers and content, never filenames. Excel cells and digital PDF text read directly. Image-only pages use local macOS Vision OCR, with difficult tables re-read in row strips. | The brief warns that names mislead. Local OCR keeps scans off third-party services. |
| **Extraction and confidence** | Every observation records file, page or cell, excerpt, method and confidence. Spreadsheet cells and digital text are high or medium confidence. Values inferred from other values (such as entity type from a name suffix) are medium. OCR is always low. | Confidence follows how a value was read. An OCR engine's score is not treated as a calibrated probability. |
| **Conflicts** | Reconciliation links records by stable keys and keeps all alternatives with their evidence. The canonical field stays empty until a person resolves it. Historical records are distinguished by date. | Neither source silently wins. The sample has five original source conflicts. |
| **Business rules** | Sixteen deterministic checks (R01–R16) from `guideline.v2.json`, version `knight-mockup-2026-10-30.v2`. Each result has a reason, affected fields, evidence and rule version. Dates use the application date. | Reproducible and auditable. Rules change through versioned configuration, not prompts. |
| **AI services** | Advisory summary, concerns, actions, industry context and a broker draft, via the official OpenAI SDK to Fireworks GPT-OSS-120B. The input is an allowlisted, pseudonymized view. Output is schema-validated, citation IDs are checked, and sources are restored locally. Results are cached (encrypted) and labelled live or cached. | The brief asks for AI with industry knowledge. Keeping it advisory protects the rule outcome from model errors. |
| **Data storage** | SQLite metadata plus content-addressed blobs. Sensitive columns, originals, OCR and AI caches are encrypted (Fernet: AES-128-CBC with HMAC-SHA256, bound to their context). Artifacts are hash-checked on load. | Simple and inspectable for a prototype. Encryption is at the application layer, so copied files reveal nothing without the key. |
| **User interface** | Streamlit. Redacted default review. Authorized source review with the original scan beside its OCR. Rules, conflicts, AI, correction, history and export screens. | One consolidated view, as the brief asks, with personal data shown only when needed. |
| **Workflow orchestration** | Recorded stages per run: read, extract, reconcile, rules, AI. A failed document becomes a visible exception, not a failed submission. Corrections rerun reconciliation and rules from stored observations, creating a new run. | Every outcome can be traced to its run, inputs and versions. |

## Trust boundaries

| Boundary | What crosses it | Controls in place |
|---|---|---|
| Broker → system | Attachment bytes | Treated as data, never instructions; archive limits; content hashing; per-document failure isolation. |
| Browser → app | Sign-in, review actions | Loopback-only HTTP; XSRF protection; salted PBKDF2 passwords (600,000 rounds); 5 failures lock an account for 5 minutes; 15-minute idle and 1-hour absolute session limits; every action re-checked on the server by role. |
| Redacted → source view | Original scans, OCR text, names, identifiers | Reviewer or admin only. A reason of at least 8 characters, a 5-minute grant, and audited open, close and expiry. Images and exports are inlined, not served from public media URLs. |
| App → disk | Originals, fields, caches, audit | Authenticated encryption; key in a private folder (0700 directory, 0600 files) outside the data; HMAC-linked audit chain with an anchor stored next to the key. |
| App → model provider | Pseudonymized facts and evidence metadata | Allowlist only: aliases for drivers, vehicles and documents; ages instead of birthdates; no names, licence, tax, policy, claim or VIN numbers, filenames, addresses, notes or excerpts. HTTPS to the provider's official host only. Raw-document AI fallback disabled. |

## Not claimed

The prototype is single-user and local. It does **not** provide anonymity, since operational facts such as dates, states, claim amounts and points still reach the provider. It also does not provide:

- tamper-proof audit storage;
- compliance certification;
- SSO, multi-tenancy or cloud key management;
- TLS on localhost;
- automatic retention;
- forensic erasure.

Whoever controls this OS account and the key is trusted. Plaintext exists in memory and briefly in private temporary files during parsing. The earlier videos and the supplied sample files are fictional historical artifacts outside the secure store.

## Proposed: production architecture

```mermaid
flowchart LR
  MB["Monitored intake mailbox<br/>or broker portal"] --> SC["Malware and type scanning"]
  SC --> Q["Durable queue"]
  Q --> W["Stateless workers<br/>parse · OCR service · extract · reconcile · rules"]
  W --> OS[("Object storage<br/>per-tenant keys")]
  W --> DB[("Managed database<br/>row-level isolation")]
  W --> AIG["AI gateway<br/>allowlist · budgets · provider contract"]
  AIG --> LLM["Model provider<br/>zero-retention terms"]
  SSO["SSO + central authorization"] --> APP["Review application<br/>TLS everywhere"]
  APP --> DB
  KMS["KMS<br/>envelope keys · rotation"] -.-> OS
  KMS -.-> DB
  W -.-> OBS["Monitoring · retries · dead-letter queue"]
  APP -.-> AUD[("Audit log<br/>append-only, externally anchored")]
  classDef proposed stroke-dasharray: 5 5
  class MB,SC,Q,W,OS,DB,AIG,LLM,SSO,APP,KMS,OBS,AUD proposed
```

| Concern | Production design (proposed, not built) |
|---|---|
| Scale | Queue-driven workers scale with email volume. Idempotent stages are keyed by content hash and run ID. Per-tenant model budgets and backpressure. |
| Reliability | Retries with backoff, a dead-letter queue, stage-level monitoring and alerting, and replay from stored observations. OCR moves to a service so it no longer depends on macOS. |
| Identity and access | SSO (OIDC or SAML), central role and attribute policies, just-in-time source grants with approval, periodic access review. |
| Encryption | KMS envelope encryption with rotation, TLS everywhere, secrets in a managed vault. |
| Audit | Append-only, write-once storage with an external anchor, retention aligned to policy, and monitoring for unusual access. |
| Privacy and compliance | Retention schedules, legal holds and residency defined with Knight's compliance team for each jurisdiction. Provider data-processing and zero-retention terms. Obligations to confirm with Knight include, for example, state insurance data-security laws, motor vehicle record use restrictions and consumer privacy rules. These are questions, not legal conclusions. |

## Assumptions and clarifying questions

- **Assumption:** the schedule's experience column means US or Canadian CDL years.
- **Questions:**
  - Which date anchors and IFTA filing grace periods apply?
  - Is the owner an active driver?
  - What is the Texas operating territory (north of I-10), given the quote says "48 states"?
  - How should Illinois selectivity be handled?
  - What do the undefined guideline terms mean ("serious SAFER", "acceptable DOT medical", straight versus box trucks)?
- **Two separate requirements:** IFTA needs the **latest four completed quarters**. Prior liability continuity is a separate **three-year** check.
