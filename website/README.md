# A2A Registry Website

Modern React-based website for the A2A Registry, featuring real-time search, filtering, and a beautiful UI.

## Development

```bash
# Install dependencies
npm install

# Run development server
npm run dev
# Visit http://localhost:5173

# Build for production
npm run build
```

## Live registry refresh

The public register keeps its last available observations while refreshing. Each browser refresh has one 15-second budget across all agent pages and response bodies; leaving the page aborts the attempt. A failed or timed-out walk keeps the previous rows and offers **Retry refresh**, without resetting filters. Categories refresh independently and keep their previous labels if unavailable. There is no automatic retry. Offset pagination remains a completed API walk, not a transactional catalog snapshot; existing ordering and duplicate handling are unchanged.

## How It Works

1. **Data Source**: Prerenders agent pages from a registry snapshot (local or private D1 via `cloudflare/scripts/build-website.mjs`, or the public API)
2. **Build Output**: Static assets served by the Cloudflare site Worker
3. **CI/CD**: `refresh-cloudflare-site.yml` rebuilds and releases the site hourly

## Tech Stack

- **React 18** - UI framework
- **Vite** - Build tool
- **Tailwind CSS** - Styling
- **Lucide React** - Icons

## Features

- 🔍 Real-time search
- 🏷️ Tag-based filtering
- 📊 Live statistics
- 📱 Fully responsive
- ⚡ Fast and modern
- 🎨 Beautiful gradients

## File Structure

```
website/
├── src/
│   ├── App.jsx         # Main React component
│   ├── main.jsx        # Entry point
│   └── index.css       # Tailwind CSS
├── public/
│   └── logo.svg        # Site logo
├── index.html          # HTML template
├── package.json        # Dependencies
├── vite.config.js      # Build config
└── tailwind.config.js  # Tailwind config
```

## Deployment

The website is automatically built and deployed via GitHub Actions when:
- New agents are added
- Website code is updated
- Manually triggered

The build process:
1. Generates fresh `registry.json` from agent files
2. Builds the React app
3. Deploys to GitHub Pages