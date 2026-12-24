name: gold-bot
on:
  schedule:
    - cron: "*/5 * * * *"
  workflow_dispatch:
    inputs:
      auto:
        description: "تشغيل تلقائي من المؤقت"
        required: false
        default: "false"
permissions:
  contents: write
concurrency: gold-bot
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: |
          if [ "${{ inputs.auto }}" = "true" ]; then export GITHUB_EVENT_NAME=schedule; fi
          python3 bot.py
        env:
          TD_API_KEY: ${{ secrets.TD_API_KEY }}
          NTFY_TOPIC: ${{ secrets.NTFY_TOPIC }}
      - run: |
          git config user.name bot
          git config user.email bot@users.noreply.github.com
          git add state.json
          git diff --cached --quiet || (git commit -m state && git push)
