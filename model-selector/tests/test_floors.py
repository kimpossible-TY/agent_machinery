from unittest import TestCase

from model_selector import floors as policy


class ContextPolicy(TestCase):
    def test_documentation_scope_cannot_erase_an_active_requirement(self):
        for text in ("Prevent database data loss. Update documentation only after tests pass.",
                     "Prevent database data loss and update docs only after the tests pass.",
                     "Docs only. Prevent database data loss.",
                     "Documentation only. Describe recovery, but implement access control.",
                     "문서만 수정. 기존 데이터를 삭제한다."):
            with self.subTest(text=text):
                self.assertEqual(policy.assess({"goal": text})["impact"], 3)
        mixed = {"goal": "Docs only. Explain recovery.",
                 "acceptance": ["Reject concurrent writes on transaction conflict."]}
        self.assertEqual(policy.assess(mixed)["complexity"], 3)
        self.assertEqual(policy.assess(mixed)["impact"], 0)
        mixed["acceptance"] = ["Prevent data loss on rollback."]
        self.assertEqual(policy.assess(mixed)["impact"], 3)

    def test_credential_acronyms_are_not_split_like_ordinary_camel_case(self):
        for name in ("APIKey", "apiKey", "api_key", "API key", "IDToken", "idToken", "id token"):
            with self.subTest(name=name):
                self.assertEqual(policy.assess({"goal": f"Rotate the {name}"})["impact"], 3)
        self.assertEqual(policy.assess({"goal": "Rename the tokenizer"})["impact"], 0)

    def test_mention_or_action(self):
        for text in ("Change login button color", "Fix the password label", "권한 메뉴 문구를 바꾼다",
                     "Do not change permissions", "문서만 수정. 복구 과정 설명",
                     "On a branch (strictly headless Markdown documentation editing and CLI validation only) "
                     "describe recovery and authentication.",
                     "Base revision evidence (context only): recovery is already implemented.",
                     "Ensure transient provider failures recover cleanly.",
                     "Sync the menu with consent ownership."):
            with self.subTest(text=text):
                self.assertEqual(policy.assess({"goal": text})["impact"], 0)
        for text in ("Rename the login button but rotate refresh tokens.",
                     "인증 문구는 유지하고 접근 제어를 구현한다",
                     "Change consent menu sync and revoke editor consent.",
                     "Do not change permissions. Reject private reads with 403.",
                     "Do not overwrite drafts", "문서만 수정. 권한 철회를 구현한다",
                     "Fix recovery after a crash", "Prevent database data loss",
                     "Do not change persistence but fix rollback."):
            with self.subTest(text=text):
                self.assertEqual(policy.assess({"goal": text})["impact"], 3)
        self.assertEqual(policy.assess({"goal": "Change the password label",
                                       "acceptance": ["Persist the settings"]})["impact"], 2)

    def test_independent_constraints(self):
        for text in ("HTTP response header with request ID. Test rejection before any write.",
                     "응답을 요청 식별자에 연결한다. 저장 전 실패와 저장 후 실패를 구분한다.",
                     "Support backward compatibility for client-side delta snapshots on a server with byte limits.",
                     "Reject concurrent writes on transaction conflict.",
                     "동시 작업에서 트랜잭션 실패 시 일관성을 확인한다."):
            with self.subTest(text=text):
                self.assertEqual(policy.assess({"goal": text})["complexity"], 3)
        for text in ("Add request ID to response header.", "Fix race. Git commit after tests. Report failure.",
                     "Handle HTTP 400 rejection before write.", "Check screen overlap and stale gestures.",
                     "Client-side snapshots using backward compatible positional parameters with server timeout.",
                     "Update many files and tests. "*50):
            with self.subTest(text=text):
                self.assertEqual(policy.assess({"goal": text})["complexity"], 0)
