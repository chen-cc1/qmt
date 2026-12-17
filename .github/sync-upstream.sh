#!/usr/bin/env bash
set -euo pipefail

git fetch --no-tags https://github.com/Xorcerer/qmt.git refs/heads/main
upstream=$(git rev-parse FETCH_HEAD)
if git merge-base --is-ancestor "$upstream" HEAD; then
    echo "已包含上游 $upstream"
    exit 0
fi

branch="sync/upstream-${upstream:0:12}"
repo="repos/$GITHUB_REPOSITORY"
existing=$(gh api "$repo/pulls?state=all&base=main&head=$GITHUB_REPOSITORY_OWNER:$branch" --jq '.[0].html_url // empty')
if [[ -n "$existing" ]]; then
    echo "已有同步记录 $existing"
    exit 0
fi

git config user.name 'github-actions[bot]'
git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
if tree=$(git merge-tree --write-tree HEAD "$upstream"); then
    revision=$(git commit-tree "$tree" -p HEAD -p "$upstream" \
        -m "chore: 同步 QMT 上游 ${upstream:0:12}" -m '影响：更新 QMT 网关，需通过 Windows 回归并人工审核')
    note='请核对 Windows 回归结果和交易权限，使用 Create a merge commit 合并，保留上游历史。'
else
    status=$?
    [[ $status == 1 ]] || exit "$status"
    echo "$tree"
    revision=$upstream
    note='存在合并冲突，请在此分支合入 main 并解决冲突，再运行 Windows 回归。'
fi

# 推送成功后创建 PR 可能失败。重跑只复用同一棵树、同一组父提交。
if prior=$(git rev-parse --verify --quiet "refs/remotes/origin/$branch"); then
    if [[ $(git show -s --format='%T %P' "$prior") != $(git show -s --format='%T %P' "$revision") ]]; then
        echo "::error::$branch 已有其他改动，请人工核对。"
        exit 1
    fi
    revision=$prior
else
    git push origin "$revision:refs/heads/$branch"
fi
gh api "$repo/pulls" -f base=main -f head="$branch" -F draft=true \
    -f title="chore: 同步 QMT 上游 ${upstream:0:12}" \
    -f body="上游 https://github.com/Xorcerer/qmt/commit/$upstream

$note" --jq .html_url
if [[ "$revision" == "$upstream" ]]; then
    echo "::error::$note"
    exit 1
fi
echo "revision=$revision" >> "$GITHUB_OUTPUT"
