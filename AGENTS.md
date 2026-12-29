# Workspace Rules

## Release Tag After Commit & Push

每次完成 `git commit` 並 `git push` 後，務必接著建立並推送對應的 **release tag**：

1. 先檢查現有 tag（`git tag -l --sort=-creatordate | Select-Object -First 5`）。
2. 命名方式：
   - 若使用者有指定版本號，直接使用該 tag。
   - 若未指定，使用 `v<version>-<YYYYMMDD-HHmm>`（`<version>` 參考 `android/app/build.gradle` 的 `versionName`，避免與既有 tag 衝突）或依既有語意化版本遞增。
3. 以 annotated tag 建立並推送：
   - `git tag -a <tag> -m "<commit 摘要>"`
   - `git push origin <tag>`
4. 若同一流程有同步推送至 `HGhub_Web`，也一併在該倉庫建立並推送相同的 tag。
5. 若建立或推送 tag 失敗，需明確回報原因。
