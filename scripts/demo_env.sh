# Demo setup in one step (Git Bash). Run from the repo folder, with your venv active:
#
#     source scripts/demo_env.sh
#
# Use `source` (not `bash scripts/demo_env.sh`): only a sourced script can leave variables in
# your terminal. All the real work is in Python (scripts/seed_demo.py, scripts/demo_env.py);
# this file only reads passwords without showing them and keeps the results as variables.
#
# What it does:
#   1. sets BASE to the live API
#   2. seeds the demo user (wallets, Mum, the four rules as drafts). The first time, it offers to
#      create the account and asks you to paste the CODE from the verification email.
#   3. signs in the demo user, the admin, smoke2 and smoke3 -> AUTH, ADMIN, AUTH_B, AUTH_R
#   4. sets the ids the demo script uses (rules, wallets, user, smoke3's split and payout)
#   5. prints which variables are set, never their values
#
# Passwords: typed (hidden), or put in .env to skip typing: SEED_DEMO_PASSWORD, SMOKE_ADMIN_EMAIL,
# SMOKE_ADMIN_PASSWORD, DEMO_SMOKE2_PASSWORD, DEMO_SMOKE3_PASSWORD. Leave one blank to skip it.
# Access tokens last 15 minutes: run this again right before you record (about 10 seconds).
# AUTH, ADMIN, AUTH_B and AUTH_R are WHOLE headers: use them as  curl -H "$AUTH" ...
# (not "Authorization: Bearer $AUTH", which would say "Bearer" twice).

export BASE="https://paysplit-api-m3xg.onrender.com"
DEMO_EMAIL="nifetanny+demo@gmail.com"
SMOKE2_EMAIL="nueltanny+smoke2@gmail.com"
SMOKE3_EMAIL="nifetanny+smoke3@gmail.com"

# Value of KEY from .env (empty if missing). Never printed.
_demo_dotenv() { [ -f .env ] && grep -E "^$1=" .env | tail -n 1 | tr -d '\r' | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }

# Hidden prompt unless .env already has it. Result in the variable named by $3.
_demo_secret() {
  local value
  value="$(_demo_dotenv "$1")"
  if [ -z "$value" ]; then
    read -r -s -p "$2 (hidden, Enter to skip): " value
    echo >&2
  fi
  printf -v "$3" '%s' "$value"
}

if [ ! -f scripts/demo_env.py ]; then
  echo "Run this from the paysplit-api folder: cd to it, then source scripts/demo_env.sh" >&2
  return 1 2>/dev/null || exit 1
fi

echo "Waking the API (the free plan sleeps; this can take a minute)..." >&2
curl -s -m 90 -o /dev/null "$BASE/health"

_demo_secret SEED_DEMO_PASSWORD "Demo user password ($DEMO_EMAIL)" _DEMO_PW
_DEMO_ADMIN_EMAIL="$(_demo_dotenv SMOKE_ADMIN_EMAIL)"
if [ -z "$_DEMO_ADMIN_EMAIL" ]; then read -r -p "Admin email: " _DEMO_ADMIN_EMAIL; fi
_demo_secret SMOKE_ADMIN_PASSWORD "Admin password" _DEMO_ADMIN_PW
_demo_secret DEMO_SMOKE2_PASSWORD "smoke2 password ($SMOKE2_EMAIL)" _DEMO_S2_PW
_demo_secret DEMO_SMOKE3_PASSWORD "smoke3 password ($SMOKE3_EMAIL)" _DEMO_S3_PW

# Seed (safe to repeat: anything that already exists is kept).
if [ -n "$_DEMO_PW" ]; then
  echo "Seeding the demo user..." >&2
  if ! SEED_DEMO_PASSWORD="$_DEMO_PW" python scripts/seed_demo.py --base-url "$BASE" --email "$DEMO_EMAIL"; then
    echo >&2
    echo "Sign-in failed. If the demo account doesn't exist yet, type y to create it now" >&2
    echo "(you'll paste the CODE from the verification email). If you mistyped the password, type n and run again." >&2
    read -r -p "Create the demo account now? (y/n) " _demo_answer
    if [ "$_demo_answer" = "y" ]; then
      SEED_DEMO_PASSWORD="$_DEMO_PW" python scripts/seed_demo.py --base-url "$BASE" --email "$DEMO_EMAIL" --signup
    fi
  fi
fi

echo "Signing in and collecting ids..." >&2
eval "$(DEMO_PW="$_DEMO_PW" ADMIN_EMAIL="$_DEMO_ADMIN_EMAIL" ADMIN_PW="$_DEMO_ADMIN_PW" \
  SMOKE2_PW="$_DEMO_S2_PW" SMOKE3_PW="$_DEMO_S3_PW" \
  python scripts/demo_env.py --base-url "$BASE" --demo-email "$DEMO_EMAIL" \
  --smoke2-email "$SMOKE2_EMAIL" --smoke3-email "$SMOKE3_EMAIL" | tr -d '\r')"

# Forget the passwords now that the tokens exist.
unset _DEMO_PW _DEMO_ADMIN_PW _DEMO_S2_PW _DEMO_S3_PW _DEMO_ADMIN_EMAIL _demo_answer

echo >&2
echo "Variables (values hidden):" >&2
for _demo_var in BASE AUTH ADMIN AUTH_B AUTH_R DEMO_USER_ID WALLET_ID RENT_WALLET_ID CAR_WALLET_ID \
  EMERGENCY_WALLET_ID MUM_BENEFICIARY_ID RULE_RENT_ID RULE_MUM_ID RULE_CAR_ID RULE_EMERGENCY_ID \
  SMOKE3_SPLIT_ID SMOKE3_PAYOUT_ID; do
  if [ -n "${!_demo_var}" ]; then echo "   set      $_demo_var" >&2; else echo "   NOT SET  $_demo_var" >&2; fi
done
unset _demo_var
echo "Use the tokens as whole headers, e.g.  curl -s \$BASE/v1/me -H \"\$AUTH\"" >&2
