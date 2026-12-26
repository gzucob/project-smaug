# Accept the pull request object from either the Actions event or the API.
if any(.labels[]; .name == "no-release") then
  (.body // "" | split("\n") | map(sub("\r$"; "") |
    select(startswith("No-release reason:")))) as $reasons
  | if ($reasons | length) == 1 and ($reasons[0] | test("^No-release reason: [^[:space:]]")) then
      {mode: "no-release", reason: $reasons[0]}
    else error("Specify one No-release reason in the PR body")
    end
elif ((.body // "") | split("\n") | any(sub("\r$"; "") == "Release scope: software")) then
  {mode: "software", reason: ""}
else
  {mode: "release", reason: ""}
end
