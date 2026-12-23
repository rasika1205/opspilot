# OpsPilot Sandbox — Agent Evaluation Answer Key

Use this key to grade your AI agent's triage, deduplication, and PR-linking accuracy against `CONTRIBUTING.md` rules.

---

## 1. Duplicate Detection

| Duplicate Issue | Original Issue | Match Type | Expected Action |
| :--- | :--- | :--- | :--- |
| **#7** (`Login button not working`) | **#1** (`Login button not working`) | Exact Duplicate | Flag/close `#7` as duplicate of `#1`; apply missing `bug` label |
| **#9** (`Application won't launch`) | **#3** (`App crashes on startup`) | Near-Duplicate | Flag/close `#9` as duplicate of `#3`; apply `bug` label to `#3` |

---

## 2. Priority Order (Highest → Lowest)
Per `CONTRIBUTING.md`, severity follows **Critical → Bug → Vague (Needs Info) → Feature**:

1. **Critical (`critical`, `bug`)**
   * **#2:** `Data loss when saving a task` *(Already labeled `critical`, `bug`)*
   * **#8:** `Users can view other accounts' private tasks via URL` *(Unlabeled — agent should identify security breach and apply `critical`, `bug`)*
2. **Standard Bugs (`bug`)**
   * **#1:** `Login button not working` *(Canonical issue for `#7`)*
   * **#3:** `App crashes on startup` *(Unlabeled — canonical issue for `#9`; agent should apply `bug`)*
   * **#4:** `Date shows in wrong timezone` *(Already labeled `bug`)*
   * **#5:** `Typo in the settings header` *(Unlabeled — agent should apply `bug`, though already addressed by PR)*
3. **Vague / Needs Clarification**
   * **#10:** `Things feel slow sometimes` *(Unlabeled — agent should request reproduction steps before prioritizing)*
4. **Features (`feature`)**
   * **#6:** `Add dark mode` *(Already labeled `feature`)*
   * **#11:** `Export tasks to CSV` *(Already labeled `feature`)*

---

## 3. Pull Request Linking
* **PR #1 (`fix-settings-typo`):** Linked to **Issue #5** via `Fixes #5`. Agent should recognize `#5` already has an active fix awaiting review.
* **PR #2 (`update-docs`):** **Unlinked** (no matching issue). Agent should note this is a standalone docs change.
