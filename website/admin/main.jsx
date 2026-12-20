import React from 'react';
import { createRoot } from 'react-dom/client';
import '../src/styles/global.css';
import Admin from '../src/react-pages/Admin.jsx';

createRoot(document.getElementById('root')).render(<Admin snapshot={import.meta.env.VITE_REGISTRY_SNAPSHOT} />);
