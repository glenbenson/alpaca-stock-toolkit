Prompt
Now I would like to combine all of the apps into one single web app.
The web page will have tabbed panels. So users will change tabs to change whick app and function they want.
This app will not include buying or selling on Alpaca But will have a tab where the user can ser the balance overview.
So the tabs I can think of are .
1. The Alpaca account overview, will bave balances and any other useful info.
2. will have the breakout scanner page. the performance page
3. Will be an insider scanner, that will alllow the user to find insider activity in several ways. 
    a. All insider actions in a time frame. make the default time frame setable and saveable by the user in a cookie for this section
    b. Insider buys or sells against a list of tickers in a time frame. 
    c.  and any other useful ways of finding insider activity.
4. A generic JSON viewer that will allow the user to load any json file and view it in a table. The table will have
    a. search
    b. Sortable columns
    c. Hideable columns
    d. Dragable columns to relocate them.
    e. and anything else usefull you can think of. 
    f. if possible save column position settings and anything related to the specific JSON file that is being viewd. So when a new file is
        loaded it will default to its original everything but of that file has changes to col position save in a cookie sndf that will only affect that file when loaded.
5. Anything else I may have forgotten that will be uesfull in researching and refining stocks to buy

If there are any decisions to make please feel free to ask me as you build 

C:\Users\glen\AppData\Local\Programs\Python\Python313\python.exe

C:\Users\glen\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe

pm2 start stock_hub.py --name stockhub --interpreter "C:\Users\glen\AppData\Local\Programs\Python\Python313\python.exe" --args "--no-browser"
pm2 save
pm2 list