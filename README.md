# YouTube Full HD (1080p) Downloader + Facebook Page Uploader

Fetches a YouTube video link, downloads **1080p Full HD** video with audio into `.mp4`, verifies both streams, and uploads it as a regular video post to your **Facebook Page** with custom **Title**, **Description**, and **Tags** (`#hashtags`).

## Setup

1. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env`:
   ```powershell
   copy .env.example .env
   ```
3. Fill in `FB_PAGE_ID` and `FB_PAGE_ACCESS_TOKEN` in `.env` (see the setup guide below).
4. Verify your Facebook Page connection:
   ```powershell
   python main.py --check-fb
   ```

---

## Usage

### Web Studio UI (Easiest)
Double-click `start_ui.bat` or run:
```powershell
python web_app.py --open
```
Opens `http://127.0.0.1:5050` in your browser with:
- YouTube 1080p metadata fetcher
- Custom **Title**, **Description**, **Tags** (`#hashtag` preview), and **Publish / Draft** toggle
- Live download & Facebook Page upload progress bars
- Facebook Page status indicator & `.env` credential editor

### CLI Interactive Mode
Double-click `download.bat` or run:
```powershell
python main.py
```
It will prompt you for:
1. YouTube video link
2. Whether to upload to your Facebook Page after downloading
3. Custom **Title**, **Description**, and **Tags** (or press `Enter` to reuse YouTube's)

### Command Line Examples

```powershell
# Download 1080p + upload to Facebook Page (prompts for custom title/description/tags)
python main.py "https://www.youtube.com/watch?v=VIDEO_ID" --upload-fb

# Fully automated upload with custom title, description, and tags
python main.py "https://www.youtube.com/watch?v=VIDEO_ID" --upload-fb --non-interactive ^
  --title "My Custom Video Title" ^
  --description "Watch this Full HD tutorial!" ^
  --tags "tutorial, coding, fullhd"

# Save to Facebook as an unpublished draft instead of publishing immediately
python main.py "https://www.youtube.com/watch?v=VIDEO_ID" --upload-fb --draft

# Download only (skip Facebook upload)
python main.py "https://www.youtube.com/watch?v=VIDEO_ID" --download-only

# Upload an already-downloaded local MP4 file directly to your Facebook Page
python main.py --fb-file "downloads\My Video [ID].mp4" --title "Custom Title" --tags "tag1, tag2"
```

---

## Step-by-Step Guide: Get Your Facebook Page ID & Long-Lived Access Token

### Part 1: Find Your `FB_PAGE_ID`
1. Open your Facebook Page in a browser (switched into your Page profile).
2. Go to **About → Page transparency** (or look at your Page URL, e.g. `facebook.com/profile.php?id=123456789012345`).
3. Copy the numeric **Page ID**.

### Part 2: Create a Meta Developer App
1. Go to [Meta for Developers](https://developers.facebook.com/) and sign in with the Facebook account that is an **Admin** of your Page.
2. Click **My Apps → Create App**.
3. Choose **Other** → **Business** as the app type, give it a name (e.g., `My Page Video Uploader`), and create the app.

### Part 3: Generate a Page Access Token
1. Open the [Graph API Explorer](https://developers.facebook.com/tools/explorer/).
2. On the right panel:
   - **Meta App**: select the app you just created.
   - **User or Page**: keep **User Token** first.
   - **Permissions**: add these three permissions:
     - `pages_show_list`
     - `pages_read_engagement`
     - `pages_manage_posts`
3. Click **Generate Access Token** and approve access to your Facebook Page in the popup.
4. Change **User or Page** dropdown from **User Token** to **your Facebook Page** under *Page Access Tokens*.
5. Copy the generated token.

### Part 4: Make the Token Long-Lived (Recommended so it doesn't expire in 1 hour)
1. Open the [Access Token Debugger](https://developers.facebook.com/tools/debug/accesstoken/).
2. Paste your **User Access Token** (from Step 3.3) and click **Debug**.
3. At the bottom, click **Extend Access Token** to get a ~60-day User Token.
4. Back in **Graph API Explorer**, paste that extended User Token into the **Access Token** box, then query:
   ```text
   me/accounts?fields=id,name,access_token
   ```
5. Copy the `id` (`FB_PAGE_ID`) and `access_token` (`FB_PAGE_ACCESS_TOKEN`) for your Page — Page tokens derived from an extended User Token do not expire on an hourly schedule.
6. Paste both into your `.env` file and run:
   ```powershell
   python main.py --check-fb
   ```
