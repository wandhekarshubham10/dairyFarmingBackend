# Dairy Farming Backend

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn app.main:app --reload --port 8000
```

Set `MONGODB_URI` and `JWT_SECRET` in `.env`. The API is available at `http://localhost:8000/api/v1`; interactive docs are at `/docs`.

Run tests with:

```bash
pytest -q
```
