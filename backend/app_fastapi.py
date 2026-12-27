
import os
import joblib
import pandas as pd
import requests
import xml.etree.ElementTree as ET
import psycopg
from werkzeug.security import check_password_hash
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
import hashlib
import secrets
import smtplib
from email.message import EmailMessage


# =========================================================
# CREATE FASTAPI APP
# =========================================================

app = FastAPI(title="AgroVision AI API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# =========================================================
# PATHS AND DATABASE
# =========================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(BASE_DIR)
ML_DIR = os.path.join(PROJECT_DIR, "ml")
DATA_DIR = os.path.join(PROJECT_DIR, "data")

os.makedirs(ML_DIR, exist_ok=True)

DATABASE_URL = os.getenv("DATABASE_URL")

def get_db_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DATABASE_URL)


# =========================================================
# LOAD AI PIPELINE
# =========================================================

pipeline_path = os.path.join(ML_DIR, "pipeline.pkl")

MODEL_URL = (
    "https://huggingface.co/agrovisionai2026/"
    "agrovision-ai-model/resolve/main/pipeline_small.pkl"
)

try:
    if not os.path.isfile(pipeline_path):
        temporary_path = pipeline_path + ".download"

        with requests.get(
            MODEL_URL,
            stream=True,
            timeout=(30, 180),
        ) as response:
            response.raise_for_status()

            with open(temporary_path, "wb") as model_file:
                for chunk in response.iter_content(
                    chunk_size=1024 * 1024
                ):
                    if chunk:
                        model_file.write(chunk)

        if os.path.getsize(temporary_path) == 0:
            raise RuntimeError("Downloaded model file is empty.")

        os.replace(temporary_path, pipeline_path)

    pipeline = joblib.load(pipeline_path)
    model = pipeline["model"]
    encoder = pipeline["encoder"]

    print("FastAPI: AI pipeline loaded successfully.")

except Exception as error:
    print("AI pipeline loading failed:", error)
    model = None
    encoder = None


# =========================================================
# LOAD AND CLEAN DATASET
# =========================================================

data_path = os.path.join(
    DATA_DIR, "historical_mandi_prices_clean.csv"
)

try:
    df = pd.read_csv(data_path).rename(
        columns={
            "date": "Date",
            "commodity": "Crop",
            "state": "State",
            "district": "District",
            "market": "Market",
            "modal_price": "Modal_Price",
        }
    )

    required_columns = [
        "Date", "Crop", "State",
        "District", "Market", "Modal_Price",
    ]

    if not set(required_columns).issubset(df.columns):
        raise ValueError("Dataset is missing required columns.")

    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")

    for column in ["Crop", "State", "District", "Market"]:
        df[column] = df[column].astype(str).str.strip()

    df["Modal_Price"] = pd.to_numeric(
        df["Modal_Price"], errors="coerce"
    )

    df = df.dropna(subset=required_columns)

    df = df.sort_values(
        ["Crop", "State", "District", "Market", "Date"]
    ).reset_index(drop=True)

    print("FastAPI: Dataset loaded:", len(df), "records.")

except Exception as error:
    print("Dataset loading failed:", error)
    df = pd.DataFrame()


# =========================================================
# REQUEST MODEL
# =========================================================

class PredictionRequest(BaseModel):
    crop: str
    state: str
    district: str
    market: Optional[str] = None
    date: Optional[str] = None


# =========================================================

# =========================================================
# AUTHENTICATION ENDPOINTS
# =========================================================

import jwt
from datetime import datetime, timedelta, timezone
from pwdlib import PasswordHash
from pydantic import EmailStr

password_hash = PasswordHash.recommended()
JWT_SECRET = os.environ.get("AGROVISION_JWT_SECRET")
if not JWT_SECRET:
    raise RuntimeError("AGROVISION_JWT_SECRET must be configured.")

JWT_ALGORITHM = "HS256"

class SignupRequest(BaseModel):
    full_name: str
    email: EmailStr
    phone: Optional[str] = None
    role: str
    password: str

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

def create_access_token(user_id: int, email: str):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": str(user_id), "email": email, "iat": now,
         "exp": now + timedelta(hours=12)},
        JWT_SECRET, algorithm=JWT_ALGORITHM
    )

def initialize_users_table():
    with get_db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                full_name VARCHAR(120) NOT NULL,
                email VARCHAR(254) UNIQUE NOT NULL,
                phone VARCHAR(25),
                role VARCHAR(20) NOT NULL CHECK (role IN ('farmer', 'buyer')),
                password_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash VARCHAR(64) UNIQUE NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                used_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

initialize_users_table()

@app.post("/auth/signup")
def signup(payload: SignupRequest):
    full_name = payload.full_name.strip()
    email = str(payload.email).strip().lower()
    role = payload.role.strip().lower()

    if len(full_name) < 2 or len(full_name) > 120:
        raise HTTPException(status_code=400, detail="Enter a valid full name.")

    if role not in ("farmer", "buyer"):
        raise HTTPException(status_code=400, detail="Choose Farmer or Buyer/Trader.")

    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    if not payload.phone:
        raise HTTPException(status_code=400, detail="Phone number is required.")

    phone_digits = "".join(ch for ch in payload.phone if ch.isdigit())

    if len(phone_digits) == 12 and phone_digits.startswith("91"):
        phone_digits = phone_digits[2:]

    if len(phone_digits) != 10 or phone_digits[0] not in "6789":
        raise HTTPException(status_code=400, detail="Enter a valid 10-digit Indian mobile number.")

    hashed = password_hash.hash(payload.password)

    try:
        with get_db_connection() as conn:
            # Serialize registrations for the same phone number.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (phone_digits,)
            )

            # Count existing accounts, including older +91/space-formatted numbers.
            count = conn.execute(
                """
                SELECT COUNT(*)
                FROM users
                WHERE RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = %s
                """,
                (phone_digits,)
            ).fetchone()[0]

            if count >= 2:
                raise HTTPException(
                    status_code=409,
                    detail="This phone number has already been used for 2 accounts. Use another number."
                )

            row = conn.execute(
                """INSERT INTO users (full_name, email, phone, role, password_hash)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                (full_name, email, phone_digits, role, hashed)
            ).fetchone()

    except psycopg.errors.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists."
        )

    return {"message": "Account created successfully.", "user_id": row[0]}

@app.post("/auth/login")
def login(payload: LoginRequest):
    email = str(payload.email).strip().lower()

    try:
        with get_db_connection() as conn:
            user = conn.execute(
                """SELECT id, full_name, email, role, password_hash
                   FROM users WHERE email = %s""",
                (email,)
            ).fetchone()

        if not user:
            raise HTTPException(status_code=401, detail="Invalid email or password.")

        stored_hash = user[4] or ""

        try:
            if stored_hash.startswith("$argon2"):
                valid = password_hash.verify(payload.password, stored_hash)
            else:
                valid = check_password_hash(stored_hash, payload.password)
        except Exception:
            valid = False

        if not valid:
            raise HTTPException(status_code=401, detail="Invalid email or password.")

        # Upgrade an older Werkzeug password hash after successful verification.
        if not stored_hash.startswith("$argon2"):
            new_hash = password_hash.hash(payload.password)
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE users SET password_hash = %s WHERE id = %s",
                    (new_hash, user[0])
                )

        return {
            "access_token": create_access_token(user[0], user[2]),
            "token_type": "bearer",
            "user": {
                "id": user[0],
                "full_name": user[1],
                "email": user[2],
                "role": user[3]
            }
        }

    except HTTPException:
        raise
    except Exception as error:
        print("LOGIN ERROR:", repr(error))
        raise HTTPException(status_code=500, detail="Unable to sign in. Check backend logs.")


# =========================================================
# FORGOT PASSWORD - SECURE EMAIL RESET
# =========================================================

class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


PASSWORD_RESET_MESSAGE = (
    "If an account exists for that email, a password reset link "
    "has been sent."
)


def send_password_reset_email(recipient: str, reset_link: str):
    sender = os.environ.get("AGROVISION_GMAIL_SENDER", "").strip()
    app_password = os.environ.get(
        "AGROVISION_GMAIL_APP_PASSWORD", ""
    ).replace(" ", "").strip()

    if not sender or not app_password:
        raise RuntimeError("Gmail sender configuration is missing.")

    message = EmailMessage()
    message["Subject"] = "AgroVision AI - Password Reset"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        "Hello,\n\n"
        "We received a request to reset your AgroVision AI password.\n\n"
        f"Use this one-time link within 15 minutes:\n{reset_link}\n\n"
        "If you did not request this, you can ignore this email.\n"
        "Your existing password will remain unchanged.\n\n"
        "AgroVision AI Support"
    )

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        smtp.login(sender, app_password)
        smtp.send_message(message)


@app.post("/auth/forgot-password")
def forgot_password(payload: ForgotPasswordRequest):
    email = str(payload.email).strip().lower()

    # Always return the same response, whether the account exists or not.
    with get_db_connection() as conn:
        user = conn.execute(
            "SELECT id, email FROM users WHERE email = %s",
            (email,)
        ).fetchone()

        if not user:
            return {"message": PASSWORD_RESET_MESSAGE}

        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(
            raw_token.encode("utf-8")
        ).hexdigest()

        conn.execute(
            """
            DELETE FROM password_reset_tokens
            WHERE user_id = %s AND used_at IS NULL
            """,
            (user[0],)
        )

        conn.execute(
            """
            INSERT INTO password_reset_tokens
                (user_id, token_hash, expires_at)
            VALUES
                (%s, %s, NOW() + INTERVAL '15 minutes')
            """,
            (user[0], token_hash)
        )

    frontend_url = os.environ.get(
        "AGROVISION_FRONTEND_URL",
        "http://localhost:5173"
    ).rstrip("/")

    reset_link = (
        f"{frontend_url}/reset-password?token={raw_token}"
    )

    try:
        send_password_reset_email(user[1], reset_link)
    except Exception:
        # Remove the unusable token if email delivery failed.
        with get_db_connection() as conn:
            conn.execute(
                """
                DELETE FROM password_reset_tokens
                WHERE token_hash = %s AND used_at IS NULL
                """,
                (token_hash,)
            )
        print("Password reset email delivery failed.")
        # Do not reveal account existence or SMTP details to the caller.

    return {"message": PASSWORD_RESET_MESSAGE}


@app.post("/auth/reset-password")
def reset_password(payload: ResetPasswordRequest):
    new_password = payload.new_password

    if (
        len(new_password) < 8
        or not any(c.isupper() for c in new_password)
        or not any(c.islower() for c in new_password)
        or not any(c.isdigit() for c in new_password)
        or not any(not c.isalnum() for c in new_password)
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Use at least 8 characters with uppercase, lowercase, "
                "number and special character."
            )
        )

    if not payload.token or len(payload.token) > 200:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired password reset link."
        )

    token_hash = hashlib.sha256(
        payload.token.encode("utf-8")
    ).hexdigest()

    new_hash = password_hash.hash(new_password)

    with get_db_connection() as conn:
        reset_record = conn.execute(
            """
            SELECT id, user_id
            FROM password_reset_tokens
            WHERE token_hash = %s
              AND expires_at > NOW()
              AND used_at IS NULL
            FOR UPDATE
            """,
            (token_hash,)
        ).fetchone()

        if not reset_record:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired password reset link."
            )

        conn.execute(
            "UPDATE users SET password_hash = %s WHERE id = %s",
            (new_hash, reset_record[1])
        )

        conn.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = NOW()
            WHERE id = %s AND used_at IS NULL
            """,
            (reset_record[0],)
        )

        # Invalidate any other outstanding reset links for this account.
        conn.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = NOW()
            WHERE user_id = %s AND used_at IS NULL
            """,
            (reset_record[1],)
        )

    return {"message": "Password reset successfully. Please sign in."}


# HOME ENDPOINT
# =========================================================

@app.get("/")
def home():
    return {
        "message": "AgroVision AI FastAPI backend is running!",
        "status": "success",
    }


# =========================================================
# DATASET-DRIVEN DROPDOWN OPTIONS
# =========================================================

@app.get("/options")
def get_options(state: Optional[str] = None, crop: Optional[str] = None,
                district: Optional[str] = None, market: Optional[str] = None):
    """Return options available for the selected state, district and market."""
    if df.empty:
        raise HTTPException(status_code=500, detail="Dataset could not be loaded.")

    def filter_value(data, column, value):
        if value:
            return data[
                data[column].fillna("").astype(str).str.strip().str.casefold()
                == value.strip().casefold()
            ]
        return data

    states = sorted(df["State"].dropna().astype(str).unique().tolist())

    state_data = filter_value(df, "State", state)
    district_data = filter_value(state_data, "District", district)
    market_data = filter_value(district_data, "Market", market)

    districts = sorted(
        state_data["District"].dropna().astype(str).unique().tolist()
    )
    markets = sorted(
        district_data["Market"].dropna().astype(str).unique().tolist()
    )
    crops = sorted(
        market_data["Crop"].dropna().astype(str).unique().tolist()
    )

    return {
        "states": states,
        "crops": crops,
        "districts": districts,
        "markets": markets,
        "coverage": {
            "dataset_records": int(len(df)),
            "state_or_territory_labels": len(states),
            "districts": int(df["District"].nunique()),
            "crops": int(df["Crop"].nunique()),
            "markets": int(df["Market"].nunique()),
            "matching_records": int(len(market_data)),
            "available_crops": len(crops),
        },
    }

@app.get("/calendar-options")
def get_calendar_options(state: Optional[str] = None,
                         district: Optional[str] = None):
    """Return crops recorded for a selected calendar location."""
    if df.empty:
        raise HTTPException(status_code=500, detail="Dataset could not be loaded.")

    subset = df.copy()

    if state:
        subset = subset[subset["State"].astype(str).str.casefold() == state.strip().casefold()]

    if district:
        subset = subset[subset["District"].astype(str).str.casefold() == district.strip().casefold()]

    return {
        "crops": sorted(subset["Crop"].dropna().astype(str).unique().tolist()),
        "record_count": int(len(subset)),
        "state": state,
        "district": district,
    }

# PREDICTION ENDPOINT
# =========================================================


# =========================================================
# HISTORICAL PRICE API - 7, 15 AND 30 DAYS
# =========================================================

@app.get("/price-history")
def get_price_history(
    state: str,
    district: str,
    crop: str,
    market: str,
    days: int = 7
):
    if days not in [7, 15, 30]:
        raise HTTPException(
            status_code=400,
            detail="Days must be 7, 15 or 30."
        )

    if df is None or df.empty:
        raise HTTPException(
            status_code=500,
            detail="Price dataset is unavailable."
        )

    history = df[
        (df["State"].str.casefold() == state.strip().casefold()) &
        (df["District"].str.casefold() == district.strip().casefold()) &
        (df["Crop"].str.casefold() == crop.strip().casefold()) &
        (df["Market"].str.casefold() == market.strip().casefold())
    ].copy()

    if history.empty:
        raise HTTPException(
            status_code=404,
            detail="No historical prices found for this selection."
        )

    latest_date = history["Date"].max()
    start_date = latest_date - pd.Timedelta(days=days - 1)

    history = history[
        (history["Date"] >= start_date) &
        (history["Date"] <= latest_date)
    ].sort_values("Date")

    daily = (
        history.groupby(history["Date"].dt.strftime("%Y-%m-%d"))["Modal_Price"]
        .mean()
        .reset_index()
    )

    records = [
        {
            "date": row["Date"],
            "price": round(float(row["Modal_Price"]), 2)
        }
        for _, row in daily.iterrows()
    ]

    return {
        "status": "success",
        "state": state,
        "district": district,
        "crop": crop,
        "market": market,
        "days_requested": days,
        "records_found": len(records),
        "latest_date": latest_date.strftime("%Y-%m-%d"),
        "historical_prices": records
    }


# =========================================================

# =========================================================
# LIVE MANDI PRICE API - AGMARKNET
# =========================================================

import time
import json

AGMARKNET_PRICE_URL = (
    "https://api.agmarknet.gov.in/v1/"
    "prices-and-arrivals/market-price/lastweek"
)

AGMARKNET_FILTERS_PATH = os.path.join(
    PROJECT_DIR, "agmarknet_filters.json"
)

LIVE_PRICE_CACHE = {}
LIVE_PRICE_CACHE_SECONDS = 300


def normalize_market_text(value):
    return " ".join(str(value or "").strip().casefold().split())


@app.get("/live-market-price")
def get_live_market_price(
    state: str,
    district: str,
    crop: str,
    market: Optional[str] = None
):
    try:
        with open(AGMARKNET_FILTERS_PATH, encoding="utf-8") as file:
            filters = json.load(file)

        state_item = next(
            (x for x in filters["state_data"]
             if normalize_market_text(x.get("state_name")) ==
             normalize_market_text(state)),
            None
        )
        if not state_item:
            raise HTTPException(status_code=404, detail="State not found.")

        state_id = state_item["state_id"]

        district_item = next(
            (x for x in filters["district_data"]
             if x.get("state_id") == state_id and
             normalize_market_text(x.get("district_name")) ==
             normalize_market_text(district)),
            None
        )
        if not district_item:
            raise HTTPException(status_code=404, detail="District not found.")

        district_id = district_item["id"]

        commodity_item = next(
            (x for x in filters["cmdt_data"]
             if normalize_market_text(x.get("cmdt_name")) ==
             normalize_market_text(crop)),
            None
        )
        if not commodity_item:
            raise HTTPException(status_code=404, detail="Crop not found.")

        markets = [
            x for x in filters["market_data"]
            if x.get("state_id") == state_id
            and x.get("district_id") == district_id
        ]

        if market:
            market_item = next(
                (x for x in markets
                 if normalize_market_text(x.get("mkt_name")) ==
                 normalize_market_text(market)),
                None
            )
        else:
            market_item = markets[0] if markets else None

        if not market_item:
            raise HTTPException(status_code=404, detail="Market not found.")

        market_id = market_item["id"]
        market_name = market_item["mkt_name"]
        commodity_id = commodity_item["cmdt_id"]

        cache_key = (state_id, district_id, market_id, commodity_id)
        now = time.monotonic()

        cached = LIVE_PRICE_CACHE.get(cache_key)
        if cached and now - cached["time"] < LIVE_PRICE_CACHE_SECONDS:
            return cached["data"]

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://agmarknet.gov.in",
            "Referer": "https://agmarknet.gov.in/",
            "User-Agent": "Mozilla/5.0"
        }

        params = {
            "marketId": market_id,
            "stateId": state_id,
            "commodityId": commodity_id,
            "includeExcel": "false"
        }

        response = requests.get(
            AGMARKNET_PRICE_URL,
            params=params,
            headers=headers,
            timeout=(10, 25)
        )
        response.raise_for_status()
        payload = response.json()

        if not payload.get("success"):
            raise HTTPException(status_code=502, detail="Agmarknet price request failed.")

        columns = payload.get("columns", [])
        date_keys = [
            c["key"] for c in columns
            if c.get("key") not in ("variety", "unitOfPrice")
        ]

        prices = []
        for row in payload.get("data", []):
            for date_key in date_keys:
                try:
                    value = float(row.get(date_key))
                    if value > 0:
                        prices.append({
                            "date": date_key,
                            "modal_price": value,
                            "variety": row.get("variety"),
                            "unit": row.get("unitOfPrice")
                        })
                except (TypeError, ValueError):
                    continue

        prices.sort(key=lambda item: item["date"], reverse=True)

        result = {
            "status": "success" if prices else "no_reported_prices",
            "source": "Agmarknet",
            "state": state_item["state_name"],
            "district": district_item["district_name"],
            "market": market_name,
            "crop": commodity_item["cmdt_name"],
            "latest_price": prices[0]["modal_price"] if prices else None,
            "latest_date": prices[0]["date"] if prices else None,
            "unit": prices[0]["unit"] if prices else "Rs./Quintal",
            "prices": prices
        }

        LIVE_PRICE_CACHE[cache_key] = {
            "time": now,
            "data": result
        }
        return result

    except HTTPException:
        raise
    except requests.RequestException as error:
        print("Agmarknet connection error:", error)
        raise HTTPException(status_code=502, detail="Agmarknet is temporarily unavailable.")
    except (ValueError, KeyError) as error:
        print("Agmarknet response error:", error)
        raise HTTPException(status_code=502, detail="Could not process Agmarknet response.")


@app.post("/predict")
def predict(data: PredictionRequest):
    if model is None or encoder is None:
        raise HTTPException(
            status_code=500,
            detail="AI model could not be loaded.",
        )

    if df.empty:
        raise HTTPException(
            status_code=500,
            detail="Dataset could not be loaded.",
        )

    crop = data.crop.strip()
    state = data.state.strip()
    district = data.district.strip()
    market = data.market.strip() if data.market else None

    date_input = data.date or pd.Timestamp.today().strftime("%Y-%m-%d")
    prediction_date = pd.to_datetime(date_input, errors="coerce")

    if pd.isna(prediction_date):
        raise HTTPException(
            status_code=400,
            detail="Invalid prediction date.",
        )

    # Match case-insensitively, then use canonical labels exactly as stored in the dataset.
    matching = df[
        (df["Crop"].str.casefold() == crop.casefold())
        & (df["State"].str.casefold() == state.casefold())
        & (df["District"].str.casefold() == district.casefold())
    ]

    if matching.empty:
        raise HTTPException(
            status_code=404,
            detail="No historical dataset records support this crop, state and district combination.",
        )

    crop = str(matching.iloc[0]["Crop"])
    state = str(matching.iloc[0]["State"])
    district = str(matching.iloc[0]["District"])

    if not market:
        markets = matching["Market"].dropna().unique()

        if len(markets) == 0:
            raise HTTPException(
                status_code=404,
                detail="No supported market data is available.",
            )

        market = markets[0]
    else:
        valid_market = matching[
            matching["Market"].str.casefold() == market.casefold()
        ]["Market"]
        if valid_market.empty:
            raise HTTPException(
                status_code=404,
                detail="The selected market has no records for this crop, state and district.",
            )
        market = str(valid_market.iloc[0])

    historical = df[
        (df["Crop"] == crop)
        & (df["State"] == state)
        & (df["District"] == district)
        & (df["Market"] == market)
        & (df["Date"] < prediction_date)
    ].sort_values("Date")

    if historical.empty:
        raise HTTPException(
            status_code=404,
            detail="No historical prices found before this date for the selected market.",
        )

    previous_price = float(historical.iloc[-1]["Modal_Price"])
    previous_3_day_avg = float(historical.tail(3)["Modal_Price"].mean())
    previous_7_day_avg = float(historical.tail(7)["Modal_Price"].mean())

    input_data = pd.DataFrame({
        "Crop": [crop],
        "State": [state],
        "District": [district],
        "Market": [market],
        "Year": [prediction_date.year],
        "Month": [prediction_date.month],
        "Day": [prediction_date.day],
        "Day_of_Week": [prediction_date.dayofweek],
        "Previous_Price": [previous_price],
        "Previous_3_Day_Avg": [previous_3_day_avg],
        "Previous_7_Day_Avg": [previous_7_day_avg],
    })

    categorical_features = ["Crop", "State", "District", "Market"]

    numerical_features = [
        "Year", "Month", "Day", "Day_of_Week",
        "Previous_Price", "Previous_3_Day_Avg",
        "Previous_7_Day_Avg",
    ]

    try:
        encoded_data = encoder.transform(
            input_data[categorical_features]
        )

        encoded_df = pd.DataFrame(
            encoded_data,
            columns=encoder.get_feature_names_out(
                categorical_features
            ),
        )

        final_input = pd.concat(
            [
                input_data[numerical_features].reset_index(drop=True),
                encoded_df.reset_index(drop=True),
            ],
            axis=1,
        )

        predicted_price = float(model.predict(final_input.values)[0])

        historical_error_metrics = {
            "evaluation_records": 3000,
            "mae_per_quintal": 839.50,
            "median_absolute_percentage_error": 6.32,
            "p90_absolute_error_per_quintal": 1259.63,
            "p90_absolute_percentage_error": 40.37,
            "r2": 0.5815,
            "label": "Historical evaluation; not a per-prediction confidence score",
        }

    except Exception as error:
        print("Prediction failed:", error)
        raise HTTPException(
            status_code=500,
            detail="Prediction failed for the selected inputs.",
        )

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO prediction_history
                    (crop_name, state, district, predicted_price, market)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (crop, state, district, predicted_price, market),
                )
    except Exception as error:
        print("Database save skipped:", error)

    return {
        "status": "success",
        "crop": crop,
        "state": state,
        "district": district,
        "market": market,
        "date": date_input,
        "previous_price": round(previous_price, 2),
        "previous_3_day_average": round(previous_3_day_avg, 2),
        "previous_7_day_average": round(previous_7_day_avg, 2),
        "historical_prices": [
            {
                "date": row["Date"].strftime("%Y-%m-%d"),
                "price": round(float(row["Modal_Price"]), 2)
            }
            for _, row in historical.tail(90).iterrows()
        ],
        "predicted_modal_price": round(predicted_price, 2),

        "historical_error_metrics": historical_error_metrics,
    }
