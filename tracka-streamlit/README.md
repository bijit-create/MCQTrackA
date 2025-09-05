# Track A — Learning Outcome Evaluator (OpenAI + Streamlit)

A Streamlit app that reads a QC workbook (Excel), asks you to upload Node JSONs per chapter, scores items with the Track A rubric (via OpenAI or heuristic fallback), and exports Excel (Question/Node/Chapter sheets).

## Local run
1. Python 3.10+ recommended
2. `python -m venv .venv && source .venv/bin/activate`  (Windows: `.venv\Scripts\activate`)
3. `pip install -r requirements.txt`
4. `streamlit run app.py`

## OpenAI key
- Enter in the app sidebar **or**
- Set env var: `export OPENAI_API_KEY=sk-...` (Windows: `setx OPENAI_API_KEY sk-...`) **or**
- Use Streamlit Secrets when hosting (Settings → Secrets).

## Deploy on Streamlit Cloud
1. Push this repo to GitHub
2. Go to https://streamlit.io/cloud → "New app" → pick your repo & `app.py`
3. Add your `OPENAI_API_KEY` under **App → Settings → Secrets**
4. Deploy.
