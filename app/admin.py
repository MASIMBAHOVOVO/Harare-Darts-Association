"""Admin dashboard blueprint for the HDA website."""
from datetime import datetime
from flask import Blueprint, render_template, redirect, url_for, flash, request, jsonify, send_file, current_app
from flask_login import login_required, current_user
from werkzeug.security import generate_password_hash
import pandas as pd
from io import BytesIO
import json
from sqlalchemy import func
from app import db
from app.auth import role_required
from app.models import (
    Team, Player, Fixture, Result, Tournament,
    Document, Committee, User, Season, GameWeek, PlayerGameWeekStats,
    MatchDetail
)

admin_bp = Blueprint('admin', __name__, url_prefix='/dashboard')


# ---------------------------------------------------------------------------
# Team Captain Dashboard
# ---------------------------------------------------------------------------
@admin_bp.route('/captain')
@role_required('captain')
def captain_dashboard():
    """Captain dashboard — view fixtures and submit scorecard results."""
    user_team = current_user.team
    game_weeks = GameWeek.query.order_by(GameWeek.week_number.asc()).all()
    # Determine the current game week for approved-results view
    current_gw = GameWeek.query.filter_by(status='current').first()
    current_gw = GameWeek.query.filter_by(status='current').first()
    current_gw = GameWeek.query.filter_by(status='current').first()

    pending_fixtures = []
    if user_team and user_team.team_number:
        tn = user_team.team_number
        # Query for fixtures where user's team is participating and result is needed:
        # 1. Fixture was played (is_played=True) but no result submitted yet, OR
        # 2. Result exists but not approved (pending admin approval), OR
        # 3. Gameweek date has passed but no approved result exists yet
        today = datetime.now().date()
        # join GameWeek directly via fixture (not through results)
        query = Fixture.query.outerjoin(Result).outerjoin(
            GameWeek, GameWeek.id == Fixture.game_week_id
        ).filter(
            (Fixture.home_team_number == tn),
            Fixture.is_bye == False,  # noqa: E712
            # Show form if: match played & no result, OR result exists but not approved, OR gameweek date passed
            db.or_(
                db.and_(
                    Fixture.is_played == True,  # noqa: E712
                    Result.id.is_(None)  # No result submitted yet
                ),
                db.and_(
                    Result.id.isnot(None),  # Result exists
                    Result.approved == False  # noqa: E712
                ),
                db.and_(
                    GameWeek.date.isnot(None),  # Has a date
                    GameWeek.date <= today,  # Date is today or in the past
                    db.or_(
                        Result.id.is_(None),  # No result submitted yet
                        Result.approved == False  # Or result not approved
                    )
                )
            )
        ).order_by(GameWeek.week_number.desc(), Fixture.id.asc())
        pending_fixtures = query.all()

    return render_template(
        'captain_dashboard.html',
        team=user_team,
        fixtures=pending_fixtures,
        game_weeks=game_weeks,
        current_gw=current_gw
    )


@admin_bp.route('/captain/submit-score/<int:fixture_id>', methods=['POST'])
@role_required('captain')
def submit_score(fixture_id):
    """Submit a scorecard result. Allowed for captains of teams in current gameweek fixtures."""
    fixture = Fixture.query.get_or_404(fixture_id)
    user_team = Team.query.get(current_user.team_id)

    # Restriction: Only the home captain may submit or amend the scorecard
    if not user_team or user_team.team_number != fixture.home_team_number:
        flash('Only the home captain can submit the scorecard.', 'danger')
        return redirect(url_for('admin.captain_dashboard'))

    # Totals (can be used as fallback or overrides)
    pairs_home_subtotal = request.form.get('pairs_home_subtotal', 0, type=int)
    pairs_away_subtotal = request.form.get('pairs_away_subtotal', 0, type=int)
    singles_home_total = request.form.get('singles_home_total', 0, type=int)
    singles_away_total = request.form.get('singles_away_total', 0, type=int)
    total_home = request.form.get('total_home', 0, type=int)
    total_away = request.form.get('total_away', 0, type=int)

    # 180s, 171s, and highest close
    one_eighties_scored = request.form.get('one_eighties_scored', '').strip()
    one_seventies_scored = request.form.get('one_seventies_scored', '').strip()
    highest_close = request.form.get('highest_close', 0, type=int)
    highest_close_player = request.form.get('highest_close_player', '').strip()
    notes = request.form.get('notes', '').strip()

    # Check if a result already exists (for resubmission/amendment)
    result = Result.query.filter_by(fixture_id=fixture.id).first()
    if result:
        # Update existing result
        result.pairs_home_subtotal = pairs_home_subtotal
        result.pairs_away_subtotal = pairs_away_subtotal
        result.singles_home_total = singles_home_total
        result.singles_away_total = singles_away_total
        result.total_home = total_home
        result.total_away = total_away
        result.one_eighties_scored = one_eighties_scored
        result.one_seventies_scored = one_seventies_scored
        result.highest_close = highest_close
        result.highest_close_player = highest_close_player
        result.submitted_by = current_user.id
        result.approved = False
        result.status = 'pending'
        result.decline_reason = None
        result.notes = notes
        result.submitted_at = datetime.now()
        
        # Clear existing match details to resave
        MatchDetail.query.filter_by(result_id=result.id).delete()
    else:
        # Create new result
        result = Result(
            fixture_id=fixture.id,
            game_week_id=fixture.game_week_id,
            pairs_home_subtotal=pairs_home_subtotal,
            pairs_away_subtotal=pairs_away_subtotal,
            singles_home_total=singles_home_total,
            singles_away_total=singles_away_total,
            total_home=total_home,
            total_away=total_away,
            one_eighties_scored=one_eighties_scored,
            one_seventies_scored=one_seventies_scored,
            highest_close=highest_close,
            highest_close_player=highest_close_player,
            submitted_by=current_user.id,
            approved=False,
            status='pending',
            notes=notes
        )
        db.session.add(result)
    
    db.session.flush()  # To get result.id if new

    # Save Pairs MatchDetails
    for i in range(1, 4):
        p1_id = request.form.get(f'pair_{i}_home_p1', type=int)
        p2_id = request.form.get(f'pair_{i}_home_p2', type=int)
        ap1_id = request.form.get(f'pair_{i}_away_p1', type=int)
        ap2_id = request.form.get(f'pair_{i}_away_p2', type=int)
        
        # Only save if at least one player is selected
        if p1_id or p2_id or ap1_id or ap2_id:
            md = MatchDetail(
                result_id=result.id,
                match_type='pair',
                match_num=i,
                home_player1_id=p1_id if p1_id else None,
                home_player2_id=p2_id if p2_id else None,
                away_player1_id=ap1_id if ap1_id else None,
                away_player2_id=ap2_id if ap2_id else None,
                home_legs_won=request.form.get(f'pair_{i}_home_lw', 0, type=int),
                away_legs_won=request.form.get(f'pair_{i}_away_lw', 0, type=int),
                home_res=request.form.get(f'pair_{i}_home_res', 0, type=int),
                away_res=request.form.get(f'pair_{i}_away_res', 0, type=int)
            )
            db.session.add(md)

    # Save Singles MatchDetails
    for i in range(1, 7):
        p1_id = request.form.get(f'single_{i}_home_p', type=int)
        ap1_id = request.form.get(f'single_{i}_away_p', type=int)
        
        if p1_id or ap1_id:
            h_lw = request.form.get(f'single_{i}_home_tlw', 0, type=int)
            a_lw = request.form.get(f'single_{i}_away_tlw', 0, type=int)
            
            # For singles, we calculate Res (point) based on legs won
            # If no explicit Res input, we assume the one with more legs wins the game point
            h_res = 1 if h_lw > a_lw else 0
            a_res = 1 if a_lw > h_lw else 0

            md = MatchDetail(
                result_id=result.id,
                match_type='single',
                match_num=i,
                home_player1_id=p1_id if p1_id else None,
                away_player1_id=ap1_id if ap1_id else None,
                home_legs_won=h_lw,
                away_legs_won=a_lw,
                home_res=h_res,
                away_res=a_res
            )
            db.session.add(md)

    db.session.commit()

    flash('Scorecard submitted successfully! Detailed results recorded.', 'success')
    return redirect(url_for('admin.captain_dashboard'))


@admin_bp.route('/fixture-secretary/decline-result/<int:result_id>', methods=['POST'])
@role_required('fixture_secretary')
def decline_result(result_id):
    """Decline a submitted scorecard result."""
    result = Result.query.get_or_404(result_id)
    reason = request.form.get('decline_reason', '').strip()
    fixture = result.fixture

    # If the result was already approved, roll back its effects on standings and player stats
    if result.approved or result.status == 'approved':
        # Revert fixture played flag
        if fixture:
            fixture.is_played = False

        # Revert team-level standings
        home_team = fixture.get_home_team() if fixture else None
        away_team = fixture.get_away_team() if fixture else None

        if home_team and away_team:
            home_team.played = max((home_team.played or 0) - 1, 0)
            away_team.played = max((away_team.played or 0) - 1, 0)

            home_team.doubles = max((home_team.doubles or 0) - (result.pairs_home_subtotal or 0), 0)
            away_team.doubles = max((away_team.doubles or 0) - (result.pairs_away_subtotal or 0), 0)
            home_team.singles = max((home_team.singles or 0) - (result.singles_home_total or 0), 0)
            away_team.singles = max((away_team.singles or 0) - (result.singles_away_total or 0), 0)
            home_team.scores = max((home_team.scores or 0) - (result.total_home or 0), 0)
            away_team.scores = max((away_team.scores or 0) - (result.total_away or 0), 0)

            # Reverse win/loss/points
            if result.total_home > result.total_away:
                home_team.won = max((home_team.won or 0) - 1, 0)
                home_team.points = max((home_team.points or 0) - 3, 0)
                away_team.lost = max((away_team.lost or 0) - 1, 0)
            elif result.total_away > result.total_home:
                away_team.won = max((away_team.won or 0) - 1, 0)
                away_team.points = max((away_team.points or 0) - 3, 0)
                home_team.lost = max((home_team.lost or 0) - 1, 0)
            else:
                # Draw — both had 1 point
                home_team.points = max((home_team.points or 0) - 1, 0)
                away_team.points = max((away_team.points or 0) - 1, 0)

        # Revert player-level stats added during approval
        gw_num = fixture.game_week.week_number if fixture and fixture.game_week else None
        if gw_num is not None:
            for md in result.match_details:
                # For singles, we previously incremented games_played and games_won (legs)
                if md.match_type == 'single':
                    if md.home_player1_id:
                        stats = PlayerGameWeekStats.query.filter_by(player_id=md.home_player1_id, game_week=gw_num).first()
                        if stats:
                            stats.games_played = max((stats.games_played or 0) - 1, 0)
                            stats.games_won = max((stats.games_won or 0) - (md.home_legs_won or 0), 0)
                    if md.away_player1_id:
                        stats = PlayerGameWeekStats.query.filter_by(player_id=md.away_player1_id, game_week=gw_num).first()
                        if stats:
                            stats.games_played = max((stats.games_played or 0) - 1, 0)
                            stats.games_won = max((stats.games_won or 0) - (md.away_legs_won or 0), 0)
                else:
                    # For pairs, reduce games_played for each player recorded
                    for pid in [md.home_player1_id, md.home_player2_id, md.away_player1_id, md.away_player2_id]:
                        if pid:
                            stats = PlayerGameWeekStats.query.filter_by(player_id=pid, game_week=gw_num).first()
                            if stats:
                                stats.games_played = max((stats.games_played or 0) - 1, 0)

            # Revert one-eighty and 171 tallies by parsing the stored strings
            if result.one_eighties_scored:
                names = [n.strip() for n in result.one_eighties_scored.split(',') if n.strip()]
                for name in names:
                    player = Player.query.filter(Player.name.ilike(f"%{name}%")).first()
                    if player:
                        stats = PlayerGameWeekStats.query.filter_by(player_id=player.id, game_week=gw_num).first()
                        if stats:
                            stats.one_eighties = max((stats.one_eighties or 0) - 1, 0)

            if result.one_seventies_scored:
                names = [n.strip() for n in result.one_seventies_scored.split(',') if n.strip()]
                for name in names:
                    player = Player.query.filter(Player.name.ilike(f"%{name}%")).first()
                    if player:
                        stats = PlayerGameWeekStats.query.filter_by(player_id=player.id, game_week=gw_num).first()
                        if stats:
                            stats.one_seventies = max((stats.one_seventies or 0) - 1, 0)

            # Revert highest close if it matches the recorded value
            if result.highest_close_player:
                parts = [p.strip() for p in result.highest_close_player.split(',') if p.strip()]
                for part in parts:
                    p_name_query = part
                    score_val = result.highest_close or 0
                    if '*' in part:
                        try:
                            p_name_query, p_score = [s.strip() for s in part.split('*')]
                            score_val = int(p_score)
                        except (ValueError, IndexError):
                            continue

                    player = Player.query.filter(Player.name.ilike(f"%{p_name_query}%")).first()
                    if player:
                        stats = PlayerGameWeekStats.query.filter_by(player_id=player.id, game_week=gw_num).first()
                        if stats and (stats.highest_checkout or 0) == score_val:
                            stats.highest_checkout = 0

    # Mark declined and clear approval
    result.status = 'declined'
    result.approved = False
    result.decline_reason = reason
    db.session.commit()

    flash('Result declined and returned to captain.', 'warning')
    return redirect(url_for('admin.fixture_sec_dashboard'))


# ---------------------------------------------------------------------------
# Secretary General Dashboard
# ---------------------------------------------------------------------------
@admin_bp.route('/secretary')
@role_required('secretary_general')
def secretary_dashboard():
    """Secretary General dashboard — manage teams, players, tournaments."""
    teams = Team.query.order_by(Team.name).all()
    players = Player.query.order_by(Player.team_id, Player.name).all()
    tournaments = Tournament.query.order_by(Tournament.date.desc()).all()
    users = User.query.order_by(User.username).all()
    agm_minutes = Document.query.filter_by(category='agm').order_by(Document.uploaded_at.desc()).all()

    # Group players by team
    players_by_team = {}
    unassigned = []
    for p in players:
        if p.team_id and p.team:
            if p.team.name not in players_by_team:
                players_by_team[p.team.name] = []
            players_by_team[p.team.name].append(p)
        else:
            unassigned.append(p)

    return render_template(
        'secretary_dashboard.html',
        teams=teams,
        players=players,
        players_by_team=players_by_team,
        unassigned_players=unassigned,
        tournaments=tournaments,
        users=users,
        agm_minutes=agm_minutes
    )


@admin_bp.route('/secretary/add-minute', methods=['POST'])
@role_required('secretary_general')
def add_minute():
    """Add typed AGM minutes."""
    title = request.form.get('title', '').strip()
    content = request.form.get('content', '').strip()
    description = request.form.get('description', '').strip()

    if not title or not content:
        flash('Title and Content are required for minutes.', 'danger')
        return redirect(url_for('admin.secretary_dashboard') + '?tab=agm-minutes')

    minute = Document(
        title=title,
        category='agm',
        file_url='', # Satisfy NOT NULL constraint
        content=content,
        description=description
    )
    db.session.add(minute)
    db.session.commit()
    flash(f'Minutes "{title}" added successfully.', 'success')
    return redirect(url_for('admin.secretary_dashboard') + '?tab=agm-minutes')


@admin_bp.route('/secretary/edit-minute/<int:doc_id>', methods=['POST'])
@role_required('secretary_general')
def edit_minute(doc_id):
    """Edit existing AGM minutes."""
    minute = Document.query.get_or_404(doc_id)
    minute.title = request.form.get('title', minute.title).strip()
    minute.content = request.form.get('content', minute.content).strip()
    minute.description = request.form.get('description', minute.description).strip()
    
    db.session.commit()
    flash(f'Minutes "{minute.title}" updated.', 'success')
    return redirect(url_for('admin.secretary_dashboard') + '?tab=agm-minutes')


@admin_bp.route('/secretary/delete-minute/<int:doc_id>', methods=['POST'])
@role_required('secretary_general')
def delete_minute(doc_id):
    """Delete AGM minutes."""
    minute = Document.query.get_or_404(doc_id)
    title = minute.title
    db.session.delete(minute)
    db.session.commit()
    flash(f'Minutes "{title}" deleted.', 'success')
    return redirect(url_for('admin.secretary_dashboard') + '?tab=agm-minutes')


@admin_bp.route('/secretary/add-team', methods=['POST'])
@role_required('secretary_general')
def add_team():
    """Add a new team with venue text input."""
    name = request.form.get('name', '').strip()
    captain_name = request.form.get('captain_name', '').strip()
    venue_name = request.form.get('venue_name', '').strip()
    phone_number = request.form.get('phone_number', '').strip()

    if not name:
        flash('Team name is required.', 'danger')
        return redirect(url_for('admin.secretary_dashboard'))

    team = Team(
        name=name,
        captain_name=captain_name,
        venue_name=venue_name,
        phone_number=phone_number
    )
    db.session.add(team)
    db.session.commit()
    flash(f'Team "{name}" added successfully.', 'success')
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/edit-team/<int:team_id>', methods=['POST'])
@role_required('secretary_general', 'fixture_secretary')
def edit_team(team_id):
    """Edit an existing team."""
    team = Team.query.get_or_404(team_id)
    team.name = request.form.get('name', team.name).strip()
    team.captain_name = request.form.get('captain_name', team.captain_name or '').strip()
    team.venue_name = request.form.get('venue_name', team.venue_name or '').strip()
    team.phone_number = request.form.get('phone_number', team.phone_number or '').strip()
    db.session.commit()
    flash(f'Team "{team.name}" updated.', 'success')
    
    if current_user.role == 'fixture_secretary':
        return redirect(url_for('admin.fixture_sec_dashboard') + '?tab=team-numbers')
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/delete-team/<int:team_id>', methods=['POST'])
@role_required('secretary_general', 'fixture_secretary')
def delete_team(team_id):
    team = Team.query.get_or_404(team_id)
    db.session.delete(team)
    db.session.commit()
    flash(f'Team "{team.name}" deleted.', 'success')
    
    if current_user.role == 'fixture_secretary':
        return redirect(url_for('admin.fixture_sec_dashboard') + '?tab=team-numbers')
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/add-player', methods=['POST'])
@role_required('secretary_general')
def add_player():
    """Add multiple players with individual payment statuses in batch."""
    team_id = request.form.get('team_id', type=int)
    names = request.form.getlist('names')
    payment_statuses = request.form.getlist('payment_statuses')

    if not team_id:
        flash('Team is required for registration.', 'danger')
        return redirect(url_for('admin.secretary_dashboard'))

    amount_map = {'fully_paid': 30.0, 'half_paid': 15.0, 'not_paid': 0.0}

    added_count = 0
    # Zip names and statuses to process them in pairs
    for name, status in zip(names, payment_statuses):
        stripped_name = name.strip()
        if stripped_name:
            amount = amount_map.get(status, 0.0)
            player = Player(
                name=stripped_name,
                team_id=team_id,
                payment_status=status,
                amount_paid=amount
            )
            db.session.add(player)
            added_count += 1
    
    if added_count > 0:
        db.session.commit()
        flash(f'{added_count} player(s) registered successfully for team.', 'success')
    else:
        flash('No player names provided.', 'warning')
        
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/edit-player/<int:player_id>', methods=['POST'])
@role_required('secretary_general')
def edit_player(player_id):
    """Edit an existing player (team, payment)."""
    player = Player.query.get_or_404(player_id)
    player.name = request.form.get('name', player.name).strip()
    team_id = request.form.get('team_id', type=int)
    player.team_id = team_id if team_id else None
    payment_status = request.form.get('payment_status', player.payment_status)
    player.payment_status = payment_status

    amount_map = {'fully_paid': 30.0, 'half_paid': 15.0, 'not_paid': 0.0}
    player.amount_paid = amount_map.get(payment_status, player.amount_paid)

    db.session.commit()
    flash(f'Player "{player.name}" updated.', 'success')
    
    # Redirect back to the page the user was on, or default to secretary dashboard
    referrer = request.form.get('referrer')
    if referrer:
        return redirect(referrer)
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/delete-player/<int:player_id>', methods=['POST'])
@role_required('secretary_general')
def delete_player(player_id):
    player = Player.query.get_or_404(player_id)
    player_name = player.name
    referrer = request.form.get('referrer')
    
    # Clear any match detail references to this player
    MatchDetail.query.filter(
        db.or_(
            MatchDetail.home_player1_id == player_id,
            MatchDetail.home_player2_id == player_id,
            MatchDetail.away_player1_id == player_id,
            MatchDetail.away_player2_id == player_id
        )
    ).update({
        MatchDetail.home_player1_id: None,
        MatchDetail.home_player2_id: None,
        MatchDetail.away_player1_id: None,
        MatchDetail.away_player2_id: None
    }, synchronize_session=False)
    
    try:
        db.session.delete(player)
        db.session.commit()
        flash(f'Player "{player_name}" deleted successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error deleting player: {str(e)}', 'danger')
    
    # Redirect back to the page the user was on, or default to secretary dashboard
    if referrer:
        return redirect(referrer)
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/add-tournament', methods=['POST'])
@role_required('secretary_general')
def add_tournament():
    name = request.form.get('name', '').strip()
    date_str = request.form.get('date', '')
    venue = request.form.get('venue', '').strip()
    description = request.form.get('description', '').strip()

    if not name or not date_str:
        flash('Tournament name and date are required.', 'danger')
        return redirect(url_for('admin.secretary_dashboard'))

    try:
        date = datetime.strptime(date_str, '%Y-%m-%dT%H:%M')
    except ValueError:
        flash('Invalid date format.', 'danger')
        return redirect(url_for('admin.secretary_dashboard'))

    results = request.form.get('results', '').strip()

    tournament = Tournament(
        name=name, date=date, venue=venue,
        description=description, results=results,
        tournament_type=request.form.get('tournament_type', 'standard'),
        is_upcoming=not bool(results), # Auto-mark as not upcoming if results exist
        is_trials=(request.form.get('tournament_type') == 'trials')
    )
    db.session.add(tournament)
    db.session.commit()
    flash(f'Tournament "{name}" added successfully.', 'success')
    return redirect(url_for('admin.secretary_dashboard'))


@admin_bp.route('/secretary/edit-tournament/<int:tournament_id>', methods=['POST'])
@role_required('secretary_general')
def edit_tournament(tournament_id):
    tournament = Tournament.query.get_or_404(tournament_id)
    tournament.name = request.form.get('name', tournament.name).strip()
    date_str = request.form.get('date', '')
    if date_str:
        try:
            tournament.date = datetime.strptime(date_str, '%Y-%m-%dT%H:%M')
        except ValueError:
            pass
    tournament.venue = request.form.get('venue', tournament.venue or '').strip()
    tournament.description = request.form.get('description', tournament.description or '').strip()
    tournament.results = request.form.get('results', tournament.results or '').strip()
    
    new_type = request.form.get('tournament_type')
    if new_type:
        tournament.tournament_type = new_type
        tournament.is_trials = (new_type == 'trials')

    # If results are entered, mark as not upcoming
    if tournament.results or tournament.results_data:
        tournament.is_upcoming = False
    
    db.session.commit()
    flash(f'Tournament "{tournament.name}" updated.', 'success')
    return redirect(url_for('admin.secretary_dashboard') + '?tab=tournaments')


@admin_bp.route('/secretary/delete-tournament/<int:tournament_id>', methods=['POST'])
@role_required('secretary_general')
def delete_tournament(tournament_id):
    tournament = Tournament.query.get_or_404(tournament_id)
    db.session.delete(tournament)
    db.session.commit()
    flash(f'Tournament "{tournament.name}" deleted.', 'success')
    return redirect(url_for('admin.secretary_dashboard') + '?tab=tournaments')


@admin_bp.route('/secretary/delete-user/<int:user_id>', methods=['POST'])
@role_required('secretary_general')
def delete_user(user_id):
    if user_id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('admin.secretary_dashboard') + '?tab=users')
    user = User.query.get_or_404(user_id)
    db.session.delete(user)
    db.session.commit()
    flash(f'User "{user.username}" deleted.', 'success')
    return redirect(url_for('admin.secretary_dashboard') + '?tab=users')


@admin_bp.route('/secretary/add-user', methods=['POST'])
@role_required('secretary_general')
def add_user():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    role = request.form.get('role', 'captain')
    full_name = request.form.get('full_name', '').strip()
    team_id = request.form.get('team_id', type=int)

    if not username or not password:
        flash('Username and password are required.', 'danger')
        return redirect(url_for('admin.secretary_dashboard'))

    if User.query.filter_by(username=username).first():
        flash('Username already exists.', 'danger')
        return redirect(url_for('admin.secretary_dashboard'))

    user = User(
        username=username,
        password_hash=generate_password_hash(password),
        role=role,
        full_name=full_name,
        team_id=team_id
    )
    db.session.add(user)
    db.session.commit()
    flash(f'User "{username}" created successfully.', 'success')
    return redirect(url_for('admin.secretary_dashboard'))


# ---------------------------------------------------------------------------
# Excel Export
# ---------------------------------------------------------------------------
@admin_bp.route('/export-league-data')
@login_required
def export_league_data():
    """Export league standings, wall of fame, and clubs to a multi-sheet Excel file."""
    if current_user.role not in ['fixture_secretary', 'secretary_general']:
        flash('Access denied.', 'danger')
        return redirect(url_for('main.index'))

    output = BytesIO()
    
    # Calculate max game weeks based on number of teams
    num_teams = Team.query.count()
    if num_teams > 0:
        if num_teams % 2 == 0:
            max_gw = (num_teams - 1) * 2
        else:
            max_gw = num_teams * 2
    else:
        max_gw = 0

    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        # --- 1. LEAGUE STANDINGS ---
        all_teams = Team.query.filter(Team.team_number.isnot(None)).all()
        # Sort: Points (desc), then Scores (desc), then Scores Difference (desc)
        teams_query = sorted(all_teams, key=lambda t: (t.points, t.scores, t.scores_difference), reverse=True)
        standings_list = []
        for i, t in enumerate(teams_query, 1):
            standings_list.append({
                'POSITION': i,
                'TEAM': t.name,
                'PLAYED': t.played,
                'WON': t.won,
                'LOST': t.lost,
                'DOUBLES': t.doubles,
                'SINGLES': t.singles,
                'SCORES AGAINST': t.scores_against,
                'SCORES DIFFERENCE': t.scores_difference,
                'SCORES': t.scores,
                'POINTS': t.points
            })
        df_standings = pd.DataFrame(standings_list)
        df_standings.to_excel(writer, sheet_name='League Standings', index=False)

        all_players = Player.query.all()

        # Helper for grid-based stats
        def build_gw_grid(stat_field):
            data_list = []
            for p in all_players:
                total_val = sum((getattr(s, stat_field, 0) or 0) for s in p.game_week_stats)
                if total_val > 0:
                    row = {'Player': p.name, 'Club': p.team.name if p.team else ''}
                    for s in p.game_week_stats:
                        val = getattr(s, stat_field, 0) or 0
                        if val > 0:
                            row[f'GW{s.game_week}'] = val
                    row['Total'] = total_val
                    data_list.append(row)
            
            if not data_list:
                return pd.DataFrame(columns=['Player', 'Club', 'Total'])
            
            df = pd.DataFrame(data_list)
            cols = ['Player', 'Club']
            existing_gws = sorted([c for c in df.columns if c.startswith('GW')], key=lambda x: int(x[2:]))
            cols.extend(existing_gws)
            cols.append('Total')
            return df[cols].sort_values(by=['Total', 'Player'], ascending=[False, True])

        # --- 2. GAMES WON (GRID) ---
        df_gw = build_gw_grid('games_won')
        df_gw.to_excel(writer, sheet_name='Games Won', index=False)

        # --- 3. HIGHEST CLOSURES ---
        hc_query = db.session.query(
            Player.name,
            Team.name.label('team_name'),
            func.max(PlayerGameWeekStats.highest_checkout).label('highest_checkout')
        ).join(PlayerGameWeekStats).join(Team, Player.team_id == Team.id).group_by(Player.id, Player.name, Team.name).filter(PlayerGameWeekStats.highest_checkout > 0).order_by(func.max(PlayerGameWeekStats.highest_checkout).desc()).all()
        
        df_hc = pd.DataFrame([{
            'Player': r.name,
            'Club': r.team_name,
            'Highest Closure': r.highest_checkout
        } for r in hc_query])
        df_hc.to_excel(writer, sheet_name='Highest Closures', index=False)

        # --- 4. MOST 180s (GRID) ---
        df_180 = build_gw_grid('one_eighties')
        df_180.to_excel(writer, sheet_name='Most 180s', index=False)

        # --- 5. MOST 171s (GRID) ---
        df_171 = build_gw_grid('one_seventies')
        df_171.to_excel(writer, sheet_name='Most 171s', index=False)

        # --- 6. REGISTERED CLUBS ---
        clubs_list = [{
            'Team Name': t.name,
            'Captain': t.captain_name or '',
            'Venue': t.venue_name or '',
            'Phone': t.phone_number or ''
        } for t in teams_query]
        pd.DataFrame(clubs_list).to_excel(writer, sheet_name='Registered Clubs', index=False)

        # --- Styling ---
        workbook = writer.book
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        
        # Website-inspired colors
        hda_gold = 'C5A13B'
        hda_dark_green = '002616'
        hda_light_green = '003D24'
        white = 'FFFFFF'
        
        # Header Style - Matches Website (Dark Green Background, Gold Text)
        header_fill = PatternFill(start_color=hda_dark_green, end_color=hda_dark_green, fill_type='solid')
        header_font = Font(color=hda_gold, bold=True) 
        alignment = Alignment(horizontal='center', vertical='center')
        border = Border(left=Side(style='thin', color='444444'), 
                        right=Side(style='thin', color='444444'), 
                        top=Side(style='thin', color='444444'), 
                        bottom=Side(style='thin', color='444444'))

        # Data Style
        data_fill = PatternFill(start_color=hda_dark_green, end_color=hda_dark_green, fill_type='solid')
        # Alternating row color (faintly lighter green)
        alt_data_fill = PatternFill(start_color='002D1A', end_color='002D1A', fill_type='solid')
        data_font = Font(color=white)
        
        # Color Accents
        red_font = Font(color='E74C3C', bold=True)
        green_font = Font(color='2ECC71', bold=True)
        bold_gold_font = Font(color=hda_gold, bold=True)
        bold_gold_underline_font = Font(color=hda_gold, bold=True, underline='single')
        
        # Top 3 Styles (used for Games Won, Highest Closures, etc.)
        top_fills = [
            PatternFill(start_color='004D2E', end_color='004D2E', fill_type='solid'), # Gold-ish green
            PatternFill(start_color='003D24', end_color='003D24', fill_type='solid'), # Silver-ish green
            PatternFill(start_color='00331D', end_color='00331D', fill_type='solid')  # Bronze-ish green
        ]

        for sheet in workbook.sheetnames:
            ws = workbook[sheet]
            
            # Fill background
            for r in range(1, 201):
                for c in range(1, 25):
                    ws.cell(row=r, column=c).fill = data_fill

            # Style data rows
            for row_idx in range(2, ws.max_row + 1):
                is_alt = row_idx % 2 == 0
                row_fill = alt_data_fill if is_alt else data_fill
                for cell in ws[row_idx]:
                    cell.fill = row_fill
                    cell.font = data_font
                    cell.border = border
                    
                    # Specific alignments
                    if sheet == 'League Standings' and cell.column == 2: # TEAM
                        cell.alignment = Alignment(horizontal='left', vertical='center')
                    else:
                        cell.alignment = alignment

            # Style headers
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = alignment
                cell.border = border
            
            # Specialized styling for League Standings columns (matching Website)
            if sheet == 'League Standings':
                # POSITION:1, TEAM:2, PLAYED:3, WON:4, LOST:5, DOUBLES:6, SINGLES:7, SA:8, SD:9, SCORES:10, POINTS:11
                for row_idx in range(2, ws.max_row + 1):
                    # Style LOST (Col 5) and SCORES AGAINST (Col 8)
                    for col_idx in [5, 8]:
                        cell = ws.cell(row=row_idx, column=col_idx)
                        cell.font = red_font
                    
                    # Style SCORES DIFFERENCE (Col 9)
                    sd_cell = ws.cell(row=row_idx, column=9)
                    try:
                        val = int(sd_cell.value)
                        if val > 0:
                            sd_cell.font = green_font
                        elif val < 0:
                            sd_cell.font = red_font
                    except:
                        pass
                    
                    # Highlight POINTS (Col 11) with gold underline like website
                    pts_cell = ws.cell(row=row_idx, column=11)
                    pts_cell.font = bold_gold_underline_font

                    # Position Badges (Col 1)
                    if row_idx == 2: # Rank 1
                        pos_cell = ws.cell(row=row_idx, column=1)
                        pos_cell.fill = PatternFill(start_color='FFD700', end_color='FFD700', fill_type='solid') # Gold
                        pos_cell.font = Font(color='000000', bold=True)
                    elif row_idx == 3: # Rank 2
                        pos_cell = ws.cell(row=row_idx, column=1)
                        pos_cell.fill = PatternFill(start_color='C0C0C0', end_color='C0C0C0', fill_type='solid') # Silver
                        pos_cell.font = Font(color='000000', bold=True)
                    elif row_idx == 4: # Rank 3
                        pos_cell = ws.cell(row=row_idx, column=1)
                        pos_cell.fill = PatternFill(start_color='CD7F32', end_color='CD7F32', fill_type='solid') # Bronze
                        pos_cell.font = Font(color='000000', bold=True)

            # Style Top 3 Rows (excluding Registered Clubs and specialized Standings rows)
            if sheet != 'Registered Clubs' and sheet != 'League Standings' and ws.max_row > 1:
                for row_idx in range(2, min(5, ws.max_row + 1)):
                    fill = top_fills[row_idx-2]
                    for cell in ws[row_idx]:
                        cell.fill = fill
                        if cell.column == 1 or cell.column == ws.max_column: # Highlight Name and Total
                            cell.font = bold_gold_font

            # Auto-adjust column width
            for col in ws.columns:
                max_length = 0
                column = col[0].column_letter
                for cell in col:
                    if cell.value:
                        length = len(str(cell.value))
                        if length > max_length:
                            max_length = length
                ws.column_dimensions[column].width = min(max_length + 2, 50)

            # Gridlines are enabled by default

    output.seek(0)
    filename = f"HDA_League_Report_{datetime.now().strftime('%Y-%m-%d')}.xlsx"
    return send_file(output, download_name=filename, as_attachment=True)


# ---------------------------------------------------------------------------
# Fixture Secretary Dashboard
# ---------------------------------------------------------------------------
@admin_bp.route('/fixture-secretary')
@role_required('fixture_secretary')
def fixture_sec_dashboard():
    """Fixture Secretary dashboard."""
    teams = Team.query.order_by(Team.name).all()
    players = Player.query.order_by(Player.name).all()
    game_weeks = GameWeek.query.order_by(GameWeek.week_number.asc()).all()

    # Pending results grouped by game week (exclude results that have been declined and returned to captains)
    pending_results = Result.query.filter(Result.approved == False, Result.status != 'declined').all()
    pending_by_gw = {}
    for r in pending_results:
        gw_num = r.game_week.week_number if r.game_week else 0
        if gw_num not in pending_by_gw:
            pending_by_gw[gw_num] = []
        pending_by_gw[gw_num].append(r)

    # Player search
    search_query = request.args.get('player_search', '').strip()
    searched_players = []
    if search_query:
        searched_players = Player.query.filter(
            Player.name.ilike(f'%{search_query}%')
        ).all()

    # Tournaments
    tournaments = Tournament.query.order_by(Tournament.date.desc()).all()

    # Approved results for current and two previous game weeks
    approved_by_gw = {}
    current_gw_local = GameWeek.query.filter_by(status='current').first()
    if current_gw_local:
        gw_nums = [n for n in [current_gw_local.week_number, current_gw_local.week_number - 1, current_gw_local.week_number - 2] if n > 0]
        if gw_nums:
            approved_results = Result.query.join(GameWeek).filter(Result.approved == True, GameWeek.week_number.in_(gw_nums)).all()
            for r in approved_results:
                gw_num = r.game_week.week_number if r.game_week else 0
                if gw_num not in approved_by_gw:
                    approved_by_gw[gw_num] = []
                approved_by_gw[gw_num].append(r)

    return render_template(
        'fixture_sec_dashboard.html',
        teams=teams,
        players=players,
        game_weeks=game_weeks,
        pending_by_gw=pending_by_gw,
        search_query=search_query,
        searched_players=searched_players,
        tournaments=tournaments,
        approved_by_gw=approved_by_gw
    )


@admin_bp.route('/fixture-secretary/assign-team-number/<int:team_id>', methods=['POST'])
@role_required('fixture_secretary')
def assign_team_number(team_id):
    """Assign a draw number to a team."""
    team = Team.query.get_or_404(team_id)
    number = request.form.get('team_number', type=int)

    if number is not None:
        # Check if number is already taken
        existing = Team.query.filter(Team.team_number == number, Team.id != team_id).first()
        if existing:
            flash(f'Number {number} is already assigned to {existing.name}.', 'danger')
            return redirect(url_for('admin.fixture_sec_dashboard'))
        team.team_number = number

    db.session.commit()
    flash(f'Team "{team.name}" assigned number {number}.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard'))


@admin_bp.route('/result/<int:result_id>')
@role_required('fixture_secretary', 'secretary_general')
def view_result(result_id):
    """View a single scorecard/result in full detail."""
    result = Result.query.get_or_404(result_id)
    fixture = result.fixture
    home_team = fixture.get_home_team() if fixture else None
    away_team = fixture.get_away_team() if fixture else None
    return render_template('view_result.html', result=result, fixture=fixture, home_team=home_team, away_team=away_team)


@admin_bp.route('/fixture-secretary/add-game-week', methods=['POST'])
@role_required('fixture_secretary')
def add_game_week():
    """Add a game week."""
    week_number = request.form.get('week_number', type=int)
    date_str = request.form.get('date', '')
    status = request.form.get('status', 'upcoming')

    if not week_number:
        flash('Week number is required.', 'danger')
        return redirect(url_for('admin.fixture_sec_dashboard'))

    existing = GameWeek.query.filter_by(week_number=week_number).first()
    if existing:
        flash(f'Game Week {week_number} already exists.', 'danger')
        return redirect(url_for('admin.fixture_sec_dashboard'))

    date = None
    if date_str:
        try:
            date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    # If setting as current, unset other current weeks
    if status == 'current':
        GameWeek.query.filter_by(status='current').update({'status': 'previous'})

    gw = GameWeek(week_number=week_number, date=date, status=status)
    db.session.add(gw)
    db.session.commit()
    flash(f'Game Week {week_number} added.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard'))


@admin_bp.route('/fixture-secretary/update-game-week-status/<int:gw_id>', methods=['POST'])
@role_required('fixture_secretary')
def update_game_week_status(gw_id):
    """Update game week status."""
    gw = GameWeek.query.get_or_404(gw_id)
    new_status = request.form.get('status', gw.status)

    if new_status == 'current':
        GameWeek.query.filter_by(status='current').update({'status': 'previous'})

    gw.status = new_status
    db.session.commit()
    flash(f'Game Week {gw.week_number} set to {new_status}.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard'))


@admin_bp.route('/fixture-secretary/delete-game-week/<int:gw_id>', methods=['POST'])
@role_required('fixture_secretary')
def delete_game_week(gw_id):
    gw = GameWeek.query.get_or_404(gw_id)
    db.session.delete(gw)
    db.session.commit()
    flash(f'Game Week {gw.week_number} and its fixtures deleted.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard') + '?tab=fixtures')


@admin_bp.route('/fixture-secretary/add-fixtures', methods=['POST'])
@role_required('fixture_secretary')
def add_fixtures():
    """Add fixtures for a game week using team numbers (e.g. '1v20')."""
    game_week_id = request.form.get('game_week_id', type=int)
    fixtures_text = request.form.get('fixtures_text', '').strip()

    if not game_week_id or not fixtures_text:
        flash('Game week and fixtures are required.', 'danger')
        return redirect(url_for('admin.fixture_sec_dashboard'))

    lines = [line.strip() for line in fixtures_text.split('\n') if line.strip()]
    added = 0
    for line in lines:
        line = line.lower().replace(' ', '')
        if 'vbye' in line or 'byev' in line:
            # Bye fixture
            parts = line.replace('vbye', ' ').replace('byev', ' ').strip().split()
            if parts:
                try:
                    team_num = int(parts[0])
                    f = Fixture(
                        game_week_id=game_week_id,
                        home_team_number=team_num,
                        away_team_number=None,
                        is_bye=True
                    )
                    db.session.add(f)
                    added += 1
                except ValueError:
                    pass
        elif 'v' in line:
            parts = line.split('v')
            if len(parts) == 2:
                try:
                    home = int(parts[0])
                    away = int(parts[1])
                    f = Fixture(
                        game_week_id=game_week_id,
                        home_team_number=home,
                        away_team_number=away
                    )
                    db.session.add(f)
                    added += 1
                except ValueError:
                    pass

    db.session.commit()
    flash(f'{added} fixture(s) added successfully.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard'))


@admin_bp.route('/fixture-secretary/approve-result/<int:result_id>', methods=['POST'])
@role_required('fixture_secretary')
def approve_result(result_id):
    """Approve a submitted scorecard result."""
    result = Result.query.get_or_404(result_id)
    fixture = result.fixture

    if result.approved or result.status == 'approved':
        flash('Result already approved.', 'info')
        return redirect(url_for('admin.fixture_sec_dashboard'))

    result.approved = True
    result.status = 'approved'
    fixture.is_played = True

    # Automated Standings Update
    home_team = fixture.get_home_team()
    away_team = fixture.get_away_team()

    if home_team and away_team:
        # Update Legs/Subtotals defensively
        home_team.played = (home_team.played or 0) + 1
        away_team.played = (away_team.played or 0) + 1
        home_team.doubles = (home_team.doubles or 0) + (result.pairs_home_subtotal or 0)
        away_team.doubles = (away_team.doubles or 0) + (result.pairs_away_subtotal or 0)
        home_team.singles = (home_team.singles or 0) + (result.singles_home_total or 0)
        away_team.singles = (away_team.singles or 0) + (result.singles_away_total or 0)
        home_team.scores = (home_team.scores or 0) + (result.total_home or 0)
        away_team.scores = (away_team.scores or 0) + (result.total_away or 0)

        # Determine winner and award points (Win = 3)
        if result.total_home > result.total_away:
            home_team.won = (home_team.won or 0) + 1
            home_team.points = (home_team.points or 0) + 3
            away_team.lost = (away_team.lost or 0) + 1
        elif result.total_away > result.total_home:
            away_team.won = (away_team.won or 0) + 1
            away_team.points = (away_team.points or 0) + 3
            home_team.lost = (home_team.lost or 0) + 1
        else:
            # Draw — both get 1 point
            home_team.points = (home_team.points or 0) + 1
            away_team.points = (away_team.points or 0) + 1

        # Automated Player Stats Update from MatchDetail
        gw_num = fixture.game_week.week_number if fixture.game_week else 0
        for md in result.match_details:
            # players list will store (player_id, legs_to_add)
            players_session = []
            
            # ACCUMULATION RULE: Only count TLW for singles in "Games Won" column
            if md.match_type == 'single':
                if md.home_player1_id: players_session.append((md.home_player1_id, md.home_legs_won))
                if md.away_player1_id: players_session.append((md.away_player1_id, md.away_legs_won))
            else:
                # For doubles/pairs matches, we record games played but don't add to "Games Won" TLW column
                # as per user's latest instruction ("a plyers TLW is 6 thats the number which is supposed to be put on games won")
                if md.home_player1_id: players_session.append((md.home_player1_id, 0))
                if md.home_player2_id: players_session.append((md.home_player2_id, 0))
                if md.away_player1_id: players_session.append((md.away_player1_id, 0))
                if md.away_player2_id: players_session.append((md.away_player2_id, 0))

            for p_id, legs_to_add in players_session:
                stats = PlayerGameWeekStats.query.filter_by(player_id=p_id, game_week=gw_num).first()
                if not stats:
                    stats = PlayerGameWeekStats(player_id=p_id, game_week=gw_num)
                    db.session.add(stats)
                stats.games_played = (stats.games_played or 0) + 1
                # Accumulate legs won for singles matches
                stats.games_won = (stats.games_won or 0) + (legs_to_add or 0)
        
        # Update highest checkouts from result.highest_close_player string
        # Format: "Player Name * 140, Another Player * 120"
        if result.highest_close_player:
            parts = [p.strip() for p in result.highest_close_player.split(',') if p.strip()]
            for part in parts:
                p_name_query = part
                score_val = result.highest_close or 0
                if '*' in part:
                    try:
                        p_name_query, p_score = [s.strip() for s in part.split('*')]
                        score_val = int(p_score)
                    except (ValueError, IndexError):
                        continue
                
                # Broader Fuzzy match: matches anywhere in the string
                player = Player.query.filter(
                    Player.name.ilike(f"%{p_name_query}%")
                ).first()
                
                if player:
                    stats = PlayerGameWeekStats.query.filter_by(player_id=player.id, game_week=gw_num).first()
                    if not stats:
                        stats = PlayerGameWeekStats(player_id=player.id, game_week=gw_num)
                        db.session.add(stats)
                    current_highest = stats.highest_checkout or 0
                    if score_val > current_highest:
                        stats.highest_checkout = score_val

        # Update 180s from result.one_eighties_scored string if player names match
        if result.one_eighties_scored:
            names = [n.strip().lower() for n in result.one_eighties_scored.split(',') if n.strip()]
            for name in names:
                # Broader Fuzzy match for 180s
                player = Player.query.filter(
                    Player.name.ilike(f"%{name}%")
                ).first()
                if player:
                    stats = PlayerGameWeekStats.query.filter_by(player_id=player.id, game_week=gw_num).first()
                    if not stats:
                        stats = PlayerGameWeekStats(player_id=player.id, game_week=gw_num)
                        db.session.add(stats)
                    stats.one_eighties = (stats.one_eighties or 0) + 1

        # Update 171s from result.one_seventies_scored string if player names match
        if result.one_seventies_scored:
            names = [n.strip().lower() for n in result.one_seventies_scored.split(',') if n.strip()]
            for name in names:
                player = Player.query.filter(
                    Player.name.ilike(f"%{name}%")
                ).first()
                if player:
                    stats = PlayerGameWeekStats.query.filter_by(player_id=player.id, game_week=gw_num).first()
                    if not stats:
                        stats = PlayerGameWeekStats(player_id=player.id, game_week=gw_num)
                        db.session.add(stats)
                    stats.one_seventies = (stats.one_seventies or 0) + 1

    db.session.commit()
    flash('Result approved, standings and player stats updated automatically.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard'))


@admin_bp.route('/fixture-secretary/update-team/<int:team_id>', methods=['POST'])
@role_required('fixture_secretary')
def update_team_standings(team_id):
    """Update team standings (Position, Team, Played, Won, Lost, Doubles, Singles, Scores, Points)."""
    team = Team.query.get_or_404(team_id)

    played = request.form.get('played', type=int)
    won = request.form.get('won', type=int)
    lost = request.form.get('lost', type=int)
    doubles = request.form.get('doubles', type=int)
    singles = request.form.get('singles', type=int)
    scores = request.form.get('scores', type=int)
    points = request.form.get('points', type=int)

    if played is not None:
        team.played = played
    if won is not None:
        team.won = won
    if lost is not None:
        team.lost = lost
    if doubles is not None:
        team.doubles = doubles
    if singles is not None:
        team.singles = singles
    if scores is not None:
        team.scores = scores
    if points is not None:
        team.points = points

    db.session.commit()
    flash(f'Standings for "{team.name}" updated.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard'))


@admin_bp.route('/fixture-secretary/update-player-stats/<int:player_id>', methods=['POST'])
@role_required('fixture_secretary')
def update_player_stats(player_id):
    """Update player stats for a specific game week."""
    player = Player.query.get_or_404(player_id)
    game_week = request.form.get('game_week', type=int)

    if not game_week:
        flash('Game week is required.', 'danger')
        return redirect(url_for('admin.fixture_sec_dashboard'))

    games_played = request.form.get('games_played', 0, type=int)
    games_won = request.form.get('games_won', 0, type=int)
    one_eighties = request.form.get('one_eighties', 0, type=int)
    one_seventies = request.form.get('one_seventies', 0, type=int)
    highest_checkout = request.form.get('highest_checkout', 0, type=int)

    # Find or create stats for this GW
    stats = PlayerGameWeekStats.query.filter_by(
        player_id=player.id, game_week=game_week
    ).first()

    if stats:
        stats.games_played = games_played
        stats.games_won = games_won
        stats.one_eighties = one_eighties
        stats.one_seventies = one_seventies
        stats.highest_checkout = highest_checkout
    else:
        stats = PlayerGameWeekStats(
            player_id=player.id,
            game_week=game_week,
            games_played=games_played,
            games_won=games_won,
            one_eighties=one_eighties,
            one_seventies=one_seventies,
            highest_checkout=highest_checkout
        )
        db.session.add(stats)

    db.session.commit()
    flash(f'GW{game_week} stats for "{player.name}" updated.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard', player_search=player.name))


@admin_bp.route('/fixture-secretary/delete-player-stats/<int:stats_id>', methods=['POST'])
@role_required('fixture_secretary')
def delete_player_stats(stats_id):
    stats = PlayerGameWeekStats.query.get_or_404(stats_id)
    player_name = stats.player.name
    db.session.delete(stats)
    db.session.commit()
    flash(f'Stats for "{player_name}" deleted.', 'success')
    return redirect(url_for('admin.fixture_sec_dashboard', player_search=player_name) + '&tab=player-stats')


@admin_bp.route('/fixture-secretary/capture-trials/<int:tournament_id>', methods=['GET', 'POST'])
@role_required('fixture_secretary')
def capture_trials(tournament_id):
    """Capture structured trial results for a tournament."""
    from app.models import Tournament
    tournament = Tournament.query.get_or_404(tournament_id)
    
    if request.method == 'POST':
        data = {}
        for cat in ['men', 'women', 'junior_men', 'junior_women']:
            cat_results = []
            positions = request.form.getlist(f'{cat}_pos[]')
            names = request.form.getlist(f'{cat}_name[]')
            one_eighties = request.form.getlist(f'{cat}_one_eighties[]')
            closures = request.form.getlist(f'{cat}_closures[]')
            points = request.form.getlist(f'{cat}_points[]')
            
            for i in range(len(names)):
                if names[i].strip():
                    try:
                        pos_val = int(positions[i]) if positions[i] else i+1
                        one_eighty_val = int(one_eighties[i]) if one_eighties[i] else 0
                        points_val = int(points[i]) if points[i] else 0
                    except (ValueError, TypeError):
                        pos_val = i + 1
                        one_eighty_val = 0
                        points_val = 0
                        
                    cat_results.append({
                        'pos': pos_val,
                        'name': names[i].strip(),
                        'one_eighties': one_eighty_val,
                        'closures': closures[i].strip(),
                        'points': points_val
                    })
            # Sort by position
            cat_results.sort(key=lambda x: x['pos'])
            data[cat] = cat_results
        
        tournament.results_data = json.dumps(data)
        tournament.tournament_type = 'trials'
        tournament.is_trials = True
        tournament.is_upcoming = False  # Mark as completed when results are captured
        db.session.commit()
        flash(f'Results for "{tournament.name}" captured successfully.', 'success')
        return redirect(url_for('admin.fixture_sec_dashboard', tab='tournaments'))

    return render_template('capture_trials.html', tournament=tournament)


@admin_bp.route('/fixture-secretary/capture-standard/<int:tournament_id>', methods=['GET', 'POST'])
@role_required('fixture_secretary')
def capture_standard(tournament_id):
    """Capture structured bracket results for standard-style tournaments."""
    from app.models import Tournament
    tournament = Tournament.query.get_or_404(tournament_id)

    if request.method == 'POST':
        data = {}
        for cat in ['men', 'women']:
            cat_results = []
            # Check for bracket-style inputs (8-player/doubles bracket) with actual data
            has_bracket_data = False
            for i in [1,2,3,4,5,6,7,8]:
                if (request.form.get(f'{cat}_r1_p{i}_name', '').strip() or 
                    request.form.get(f'{cat}_r1_p{i}_name1', '').strip() or 
                    request.form.get(f'{cat}_r1_p{i}_name2', '').strip()):
                    has_bracket_data = True
                    break
            if has_bracket_data:
                # Save bracket details
                bracket = {}
                # Round 1 players/pairs
                for i in [1,2,3,4,5,6,7,8]:
                    single_name = request.form.get(f'{cat}_r1_p{i}_name', '').strip()
                    name1 = request.form.get(f'{cat}_r1_p{i}_name1', '').strip()
                    name2 = request.form.get(f'{cat}_r1_p{i}_name2', '').strip()
                    score = request.form.get(f'{cat}_r1_p{i}_score', '')
                    bracket[f'r1_p{i}_name1'] = name1
                    bracket[f'r1_p{i}_name2'] = name2
                    bracket[f'r1_p{i}_score'] = score
                    if name1 and name2:
                        bracket[f'r1_p{i}_name'] = f'{name1} & {name2}'
                    elif single_name:
                        bracket[f'r1_p{i}_name'] = single_name
                    else:
                        bracket[f'r1_p{i}_name'] = name1 or name2 or ''
                # Quarter finals winners
                for i in [1,2,3,4]:
                    single_name = request.form.get(f'{cat}_r2_m{i}_name', '').strip()
                    name1 = request.form.get(f'{cat}_r2_m{i}_name1', '').strip()
                    name2 = request.form.get(f'{cat}_r2_m{i}_name2', '').strip()
                    score = request.form.get(f'{cat}_r2_m{i}_score', '')
                    bracket[f'r2_m{i}_name1'] = name1
                    bracket[f'r2_m{i}_name2'] = name2
                    bracket[f'r2_m{i}_score'] = score
                    if name1 and name2:
                        bracket[f'r2_m{i}_name'] = f'{name1} & {name2}'
                    elif single_name:
                        bracket[f'r2_m{i}_name'] = single_name
                    else:
                        bracket[f'r2_m{i}_name'] = name1 or name2 or ''
                # Semi finals winners (these are the final match players)
                for i in [1,2]:
                    single_name = request.form.get(f'{cat}_r3_s{i}_name', '').strip()
                    name1 = request.form.get(f'{cat}_r3_s{i}_name1', '').strip()
                    name2 = request.form.get(f'{cat}_r3_s{i}_name2', '').strip()
                    score = request.form.get(f'{cat}_r3_s{i}_score', '')
                    bracket[f'r3_s{i}_name1'] = name1
                    bracket[f'r3_s{i}_name2'] = name2
                    bracket[f'r3_s{i}_score'] = score
                    if name1 and name2:
                        bracket[f'r3_s{i}_name'] = f'{name1} & {name2}'
                    elif single_name:
                        bracket[f'r3_s{i}_name'] = single_name
                    else:
                        bracket[f'r3_s{i}_name'] = name1 or name2 or ''
                # Set final_p1 and final_p2 based on r3_s1 and r3_s2 (for backwards compatibility)
                bracket['final_p1_name1'] = request.form.get(f'{cat}_r3_s1_name1', '').strip()
                bracket['final_p1_name2'] = request.form.get(f'{cat}_r3_s1_name2', '').strip()
                bracket['final_p1_score'] = request.form.get(f'{cat}_r3_s1_score', '')
                bracket['final_p2_name1'] = request.form.get(f'{cat}_r3_s2_name1', '').strip()
                bracket['final_p2_name2'] = request.form.get(f'{cat}_r3_s2_name2', '').strip()
                bracket['final_p2_score'] = request.form.get(f'{cat}_r3_s2_score', '')
                bracket['final_p1_name'] = bracket['r3_s1_name']
                bracket['final_p2_name'] = bracket['r3_s2_name']
                # 3rd place match
                tp1_single_name = request.form.get(f'{cat}_third_place_p1_name', '').strip()
                tp1_name1 = request.form.get(f'{cat}_third_place_p1_name1', '').strip()
                tp1_name2 = request.form.get(f'{cat}_third_place_p1_name2', '').strip()
                tp1_score = request.form.get(f'{cat}_third_place_p1_score', '')
                tp2_single_name = request.form.get(f'{cat}_third_place_p2_name', '').strip()
                tp2_name1 = request.form.get(f'{cat}_third_place_p2_name1', '').strip()
                tp2_name2 = request.form.get(f'{cat}_third_place_p2_name2', '').strip()
                tp2_score = request.form.get(f'{cat}_third_place_p2_score', '')
                bracket['third_place_p1_name1'] = tp1_name1
                bracket['third_place_p1_name2'] = tp1_name2
                bracket['third_place_p1_score'] = tp1_score
                bracket['third_place_p2_name1'] = tp2_name1
                bracket['third_place_p2_name2'] = tp2_name2
                bracket['third_place_p2_score'] = tp2_score
                if tp1_name1 and tp1_name2:
                    bracket['third_place_p1_name'] = f'{tp1_name1} & {tp1_name2}'
                elif tp1_single_name:
                    bracket['third_place_p1_name'] = tp1_single_name
                else:
                    bracket['third_place_p1_name'] = tp1_name1 or tp1_name2 or ''
                if tp2_name1 and tp2_name2:
                    bracket['third_place_p2_name'] = f'{tp2_name1} & {tp2_name2}'
                elif tp2_single_name:
                    bracket['third_place_p2_name'] = tp2_single_name
                else:
                    bracket['third_place_p2_name'] = tp2_name1 or tp2_name2 or ''
                # Determine 3rd place winner based on scores
                try:
                    tp1_score_int = int(tp1_score or 0)
                    tp2_score_int = int(tp2_score or 0)
                    if tp1_score_int > tp2_score_int:
                        bracket['third_place_winner'] = bracket['third_place_p1_name']
                        bracket['third_place_winner1'] = tp1_name1
                        bracket['third_place_winner2'] = tp1_name2
                    else:
                        bracket['third_place_winner'] = bracket['third_place_p2_name']
                        bracket['third_place_winner1'] = tp2_name1
                        bracket['third_place_winner2'] = tp2_name2
                except:
                    bracket['third_place_winner'] = ''
                    bracket['third_place_winner1'] = ''
                    bracket['third_place_winner2'] = ''
                
                data[f'{cat}_bracket'] = bracket
                
                # Don't add fallback table data when we have a bracket
            else:
                positions = request.form.getlist(f'{cat}_pos[]')
                names = request.form.getlist(f'{cat}_name[]')
                names1 = request.form.getlist(f'{cat}_name1[]')
                names2 = request.form.getlist(f'{cat}_name2[]')
                one_eighties = request.form.getlist(f'{cat}_one_eighties[]')
                closures = request.form.getlist(f'{cat}_closures[]')
                points = request.form.getlist(f'{cat}_points[]')
                max_len = max(len(names), len(names1), len(names2))
                for i in range(max_len):
                    name = names[i].strip() if i < len(names) else ''
                    name1 = names1[i].strip() if i < len(names1) else ''
                    name2 = names2[i].strip() if i < len(names2) else ''
                    if name or name1 or name2:
                        if name1 and name2:
                            full_name = f'{name1} & {name2}'
                        elif name:
                            full_name = name
                        else:
                            full_name = name1 or name2 or ''
                        try:
                            pos_val = int(positions[i]) if (i < len(positions) and positions[i]) else i+1
                            one_eighty_val = int(one_eighties[i]) if (i < len(one_eighties) and one_eighties[i]) else 0
                            points_val = int(points[i]) if (i < len(points) and points[i]) else 0
                        except (ValueError, TypeError):
                            pos_val = i + 1
                            one_eighty_val = 0
                            points_val = 0
                        cat_results.append({
                            'pos': pos_val,
                            'name': full_name,
                            'name1': name1,
                            'name2': name2,
                            'one_eighties': one_eighty_val,
                            'closures': closures[i].strip() if i < len(closures) else '',
                            'points': points_val
                        })
            cat_results.sort(key=lambda x: x['pos'])
            data[cat] = cat_results

            # Capture summary fields separately so modal can display them
            top180_name = request.form.get(f'{cat}_top_180_name', '').strip()
            top180_value = request.form.get(f'{cat}_top_180_value', '')
            top_closure_name = request.form.get(f'{cat}_top_closure_name', '').strip()
            top_closure_value = request.form.get(f'{cat}_top_closure_value', '')

            try:
                top180_val = int(top180_value) if top180_value else 0
            except (ValueError, TypeError):
                top180_val = 0
            try:
                top_closure_val = int(top_closure_value) if top_closure_value else 0
            except (ValueError, TypeError):
                top_closure_val = 0

            data[f'{cat}_summary'] = {
                'top_180': {'name': top180_name, 'value': top180_val},
                'top_closure': {'name': top_closure_name, 'value': top_closure_val}
            }

        tournament.results_data = json.dumps(data)
        tournament.tournament_type = tournament.tournament_type or ('doubles' if request.form.get('men_r1_p1_name1') is not None else 'standard')
        tournament.is_trials = False
        tournament.is_upcoming = False
        db.session.commit()
        flash(f'Results for "{tournament.name}" captured successfully.', 'success')
        return redirect(url_for('admin.fixture_sec_dashboard', tab='tournaments'))

    template = 'capture_doubles.html' if tournament.tournament_type == 'doubles' else 'capture_standard.html'
    return render_template(template, tournament=tournament)


@admin_bp.route('/fixture-secretary/clear-tournament-results/<int:tournament_id>', methods=['POST'])
@role_required('fixture_secretary')
def clear_tournament_results(tournament_id):
    """Clear captured results and move tournament back to upcoming."""
    from app.models import Tournament
    tournament = Tournament.query.get_or_404(tournament_id)
    
    tournament.results_data = None
    tournament.results = None
    tournament.is_upcoming = True
    
    db.session.commit()
    flash(f'Results for "{tournament.name}" have been cleared and the tournament is now marked as upcoming.', 'info')
    return redirect(url_for('admin.fixture_sec_dashboard', tab='tournaments'))
