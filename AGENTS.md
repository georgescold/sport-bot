# Règles strictes — Bot Sport (`sport-bot`)

## Verrous absolus (non négociables)
1. **NE JAMAIS toucher à l'onglet `Données Nico` (ni `Données Solène`)** dans le Google Sheet `1jCijlZVgIGK-8TCbM9zwv7c3F4BSsMZNlTHV_iMzFPM` — ni cellules, ni formules, ni mise en forme, ni groupes de lignes / repli, ni scripts. Le bot agit **exclusivement** sur `Données Loys` et ses onglets dédiés (`Musculation`, `Fitness COROS`, et les onglets techniques masqués `Suivi COROS`, `Biblio COROS`, `Commandes`).
2. **Ne jamais écrire dans la colonne `Notes Nico` (col G)** de `Données Loys` (lecture seule, réservée au coach).
3. **Ne jamais substituer un modèle de la bibliothèque COROS** lorsqu'un programme de musculation libre est saisi à la main sur Discord.
4. **Ne pas réactiver l'auto-deploy Railway** (`renewed-mercy / worker`) : le bot tourne 24/7 sur `petitpc` (`C:\Users\loysc\Desktop\bot sport`, tâche planifiée `Sport-Bot-Discord` en Session 1 interactive) avec Antigravity CLI (`agy`, modèle `gemini-4-neon-high`, forfait Google AI Ultra, 0,00 € API).
